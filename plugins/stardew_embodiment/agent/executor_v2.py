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
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

from .rest_client import StardewRestClient, StardewRestError
from .schemas_v2 import MacroPlanStep, WTOutputV2
from .world_data import WorldData

ProgressFn = Callable[[str], None]

DIR_NAME = {0: "up", 1: "right", 2: "down", 3: "left"}

# WT 的本地原语 -> 真实 Mod 工具
PRIMITIVE_TO_TOOL: Dict[str, str] = {
    "fish": "fish",
    "harvest": "harvest_crops",
    "water_crops": "water_crops",
    "interact": "interact",
    "pet_animal": "interact",
    "collect_forage": "interact",
    "pickup": "interact",
    "use_tool": "use_tool",
    "chop_tree": "use_tool",
    "mine_rock": "use_tool",
    "enter_mine": "travel_to",
    "descend_mine": "explore_mine",
    "ship_item": "ship_items",
    "sleep": "sleep",
    "explore": "travel_to",
}

COMPLEX_MENU_HINTS = ("Dialogue", "ShopMenu", "NamingMenu", "CarpenterMenu", "Festival", "LevelUp", "ShippingMenu", "AnimalQuery")

BUSY_HINTS = ("还在执行", "正在执行", "请稍后")
PRECONDITION_HINTS = ("背包满", "没有鱼竿", "体力", "打烊", "商店", "没有可以交互", "背包里没有", "拿不下")


@dataclass
class ExecResult:
    ok: bool = False
    mode: str = ""
    action: str = ""
    travel_legs: List[str] = field(default_factory=list)
    steps: int = 0
    searched: List[str] = field(default_factory=list)
    needs_escalation: bool = False
    escalation_reason: str = ""
    message: str = ""
    final_map: str = ""
    final_pos: Tuple[int, int] = (0, 0)
    elapsed_sec: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok, "mode": self.mode, "action": self.action,
            "travel_legs": list(self.travel_legs), "steps": self.steps,
            "searched": list(self.searched), "needs_escalation": self.needs_escalation,
            "escalation_reason": self.escalation_reason, "message": self.message,
            "final_map": self.final_map, "final_pos": list(self.final_pos),
            "elapsed_sec": round(self.elapsed_sec, 2),
        }


class StardewExecutorV2:
    def __init__(self, rest: StardewRestClient, world: WorldData, max_seconds: float = 300.0,
                 idle_poll: float = 0.25) -> None:
        self.rest = rest
        self.world = world
        self.max_seconds = max_seconds
        self.idle_poll = idle_poll
        self.move_service = None    # 旧 v2 服务（保留兼容）
        self.move_v3 = None         # MoveDecisionRunnerV3（11 通道 ONNX）

    # ---------------- 基础 ----------------
    def _meta(self) -> Dict[str, Any]:
        return dict((self.rest.state().get("meta") or {}))

    def _player(self, meta: Dict[str, Any]) -> Dict[str, Any]:
        return dict(meta.get("player") or {})

    def _pos(self, meta: Dict[str, Any]) -> Tuple[int, int]:
        p = self._player(meta)
        return int(p.get("tile_x") or 0), int(p.get("tile_y") or 0)

    def _map(self, meta: Dict[str, Any]) -> str:
        return str(self._player(meta).get("location") or "")

    def _menu(self, meta: Dict[str, Any]) -> Dict[str, Any]:
        return dict(meta.get("menu") or {})

    def _complex_menu(self, meta: Dict[str, Any]) -> Optional[str]:
        menu = self._menu(meta)
        if not menu or not menu.get("type"):
            return None
        name = str(menu.get("type") or "")
        if any(h.lower() in name.lower() for h in COMPLEX_MENU_HINTS):
            return name
        return None

    def _wait_idle(self, timeout: float = 20.0) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                meta = self._meta()
            except StardewRestError:
                time.sleep(self.idle_poll)
                continue
            p = self._player(meta)
            if p.get("can_move") and not p.get("using_tool") and not p.get("eating"):
                return True
            time.sleep(self.idle_poll)
        return False

    def _command(self, tool: str, args: Dict[str, Any], timeout: float = 180.0,
                 retries: int = 4) -> Dict[str, Any]:
        """发动作前等空闲；动作被"上一个还在执行"拒绝时退避重试。"""
        last: Dict[str, Any] = {}
        for attempt in range(retries + 1):
            idle = self._wait_idle(10.0)
            if not idle:
                last = {"ok": False, "result": "等待游戏空闲超时（可能卡在界面/长动作），已放弃本次动作"}
                break
            try:
                resp = self.rest.command(tool, args, timeout=timeout, raise_on_error=False)
            except StardewRestError as exc:
                last = {"ok": False, "result": str(exc)}
                time.sleep(0.5 * (attempt + 1))
                continue
            result = str(resp.get("result") or "")
            if not resp.get("ok") and any(h in result for h in BUSY_HINTS) and attempt < retries:
                last = resp
                time.sleep(1.0 + attempt)
                continue
            return resp
        return last or {"ok": False, "result": "动作重试耗尽"}

    def _travel(self, dest_map: str, result: ExecResult, progress: Optional[ProgressFn]) -> bool:
        if not dest_map:
            return False
        if self._map(self._meta()) == dest_map:
            result.travel_legs.append(dest_map)
            return True
        if progress:
            progress(f"正前往 {dest_map}")
        resp: Dict[str, Any] = {}
        for attempt in range(3):
            resp = self._command("travel_to", {"location": dest_map, "detour": True}, timeout=300.0)
            result.travel_legs.append(dest_map)
            result.steps += 1
            text = str(resp.get("result") or "")
            if resp.get("ok") or "场景切换" in text:
                # travel_to 命中"跨图淡入淡出"时会提前返回，等真的落地再算到达
                for _ in range(12):
                    if self._map(self._meta()) == dest_map:
                        return True
                    time.sleep(0.4)
            time.sleep(0.3 * (attempt + 1))
        result.message = f"travel_to {dest_map} 未到达（当前 {self._map(self._meta())}）：{str(resp.get('result'))[:160]}"
        return False

    def _walk_to(self, tile: Tuple[int, int], result: ExecResult, progress: Optional[ProgressFn]) -> bool:
        x, y = int(tile[0]), int(tile[1])
        if progress:
            progress(f"走向 ({x},{y})")
        # 有 MD v3 模型就逐格推理；没有就走 Mod 的 A*
        if self.move_v3 is not None and getattr(self.move_v3.service, "available", False) and self.world is not None:
            try:
                from .grid_world import build_grid
                cur_map = self._map(self._meta())
                grid = build_grid(self.world.map_payload(cur_map), cur_map)
                if grid is not None:
                    walk = self.move_v3.walk(grid, (x, y), goal=(x, y), on_progress=progress)
                    result.steps += int(walk.get("steps") or 0)
                    if walk.get("ok"):
                        return True
                    result.message = f"MD v3 走到 ({x},{y}) 失败({walk.get('reason')})，已用 A* 兜底"
            except Exception as exc:  # noqa: BLE001
                result.message = f"MD v3 异常，回退 A*：{exc}"
        resp = self._command("move_to", {"x": x, "y": y}, timeout=120.0)
        result.steps += 1
        if not resp.get("ok"):
            result.message = f"move_to ({x},{y}): {str(resp.get('result'))[:200]}"
            return False
        return True

    def _find_entity(self, meta: Dict[str, Any], kind: str, name: str) -> Optional[Dict[str, Any]]:
        key = (name or "").strip().lower()
        if not key:
            return None
        pools: List[Dict[str, Any]] = []
        if kind in ("pet", "animal"):
            pools += list(meta.get("pets") or [])
        pools += list(meta.get("npcs") or [])
        for ent in pools:
            nm = str(ent.get("name") or ent.get("display") or "").strip().lower()
            if key in nm or nm in key:
                return ent
        return None

    def _track(self, kind: str, name: str, result: ExecResult, progress: Optional[ProgressFn],
               max_rounds: int = 5) -> bool:
        """追踪动态实体：NPC 走 Mod 的 track_npc（会跟人换图，不主动对话）；宠物/动物用 interact 贴近。"""
        if not name:
            return False
        if kind == "npc":
            if progress:
                progress(f"追上 {name}")
            try:
                resp = self.rest.post("/track_npc", {"name": name}, timeout=240.0, raise_on_error=False)
            except StardewRestError as exc:
                result.message = f"track_npc {name} 失败：{exc}"
                resp = {}
            result.steps += 1
            if resp.get("ok"):
                return True
            # 追踪端点失败时退回按坐标贴近
        for _ in range(max_rounds):
            meta = self._meta()
            ent = self._find_entity(meta, kind, name)
            if not ent:
                return False
            emap = str(ent.get("map") or ent.get("location") or self._map(meta))
            pos = ent.get("position") or (ent.get("x"), ent.get("y"))
            if emap and emap != self._map(meta):
                if not self._travel(emap, result, progress):
                    return False
                continue
            if not isinstance(pos, (list, tuple)) or len(pos) < 2:
                return False
            tile = (int(pos[0]), int(pos[1]))
            px, py = self._pos(meta)
            if max(abs(px - tile[0]), abs(py - tile[1])) <= 2:
                return True
            self._walk_to(tile, result, progress)
        meta = self._meta()
        ent = self._find_entity(meta, kind, name)
        if not ent:
            return False
        pos = ent.get("position") or (ent.get("x"), ent.get("y"))
        if isinstance(pos, (list, tuple)) and len(pos) >= 2:
            px, py = self._pos(meta)
            return max(abs(px - int(pos[0])), abs(py - int(pos[1]))) <= 3
        return False

    # ---------------- 原语 ----------------
    def _run_primitive(self, wt: WTOutputV2, step: Optional[MacroPlanStep], result: ExecResult,
                       progress: Optional[ProgressFn], target_tile: Optional[Tuple[int, int]] = None,
                       target_name: str = "") -> bool:
        cmd = wt.arrival_action.primitive_cmd
        args = dict(wt.arrival_action.primitive_args or {})
        if cmd in ("none", ""):
            result.action = "none"
            return True
        tool = PRIMITIVE_TO_TOOL.get(cmd)
        if not tool:
            result.needs_escalation = True
            result.escalation_reason = f"未知本地原语 {cmd}"
            return False
        call_args: Dict[str, Any] = {}
        tile = target_tile or (tuple(wt.destination.target_tile) if wt.destination.target_tile else None)
        if cmd == "fish":
            call_args["casts"] = int(args.get("casts") or wt.arrival_action.repeat_budget or 5)
            if tile:
                call_args["x"], call_args["y"] = int(tile[0]), int(tile[1])
            if args.get("dir") is not None:
                call_args["direction"] = DIR_NAME.get(int(args["dir"]), "down")
        elif cmd in ("harvest", "water_crops"):
            call_args["max"] = int(args.get("count") or 300)
        elif cmd in ("interact", "pet_animal", "collect_forage", "pickup"):
            if cmd == "interact" and target_name and not tile:
                call_args["npc"] = target_name
            elif tile:
                call_args["x"], call_args["y"] = int(tile[0]), int(tile[1])
            elif target_name:
                call_args["npc"] = target_name
        elif cmd in ("use_tool", "chop_tree", "mine_rock"):
            call_args["tool"] = str(args.get("tool") or ("axe" if cmd == "chop_tree" else "pickaxe" if cmd == "mine_rock" else "hoe"))
            call_args["times"] = int(args.get("times") or (10 if cmd == "chop_tree" else 3 if cmd == "mine_rock" else 1))
            if tile:
                call_args["x"], call_args["y"] = int(tile[0]), int(tile[1])
        elif cmd == "ship_item":
            item = str(args.get("item") or "")
            if not item:
                result.needs_escalation = True
                result.escalation_reason = "出货需要主 LLM 指定具体物品（ship_items 必须带 item）"
                return False
            call_args["item"] = item
            if args.get("count"):
                call_args["count"] = int(args["count"])
        elif cmd == "enter_mine":
            call_args["location"] = wt.destination.map_name or "Mine"
        elif cmd == "descend_mine":
            call_args["levels"] = int(args.get("levels") or wt.arrival_action.repeat_budget or 1)
        elif cmd == "explore":
            call_args["location"] = wt.destination.map_name
        if progress:
            progress(f"执行 {cmd}（{tool}）")
        resp = self._command(tool, call_args, timeout=900.0)
        result.steps += 1
        result.action = cmd
        result.message = str(resp.get("result") or "")[:400]
        if not resp.get("ok") and cmd == "fish" and tile:
            # 真实 spot 对不上时退回"让游戏自己找最近的岸边"
            if progress:
                progress("换自动找钓点再试一次")
            resp = self._command("fish", {"casts": int(call_args.get("casts") or 5)}, timeout=900.0)
            result.steps += 1
            result.message = str(resp.get("result") or "")[:400]
        meta = self._meta()
        menu = self._complex_menu(meta)
        if menu:
            result.needs_escalation = True
            result.escalation_reason = f"{cmd} 之后弹出了复杂界面 {menu}，交主 LLM 决策"
            return True
        if not resp.get("ok") and cmd in ("pet_animal", "interact") and target_name:
            # 宠物会走动：拿最新实时坐标再贴近一次
            for _ in range(3):
                live = self._live_entity(target_name)
                pos = (live or {}).get("position")
                if not (isinstance(pos, (list, tuple)) and len(pos) >= 2):
                    break
                resp = self._command(tool, {"x": int(pos[0]), "y": int(pos[1])}, timeout=300.0)
                result.steps += 1
                result.message = str(resp.get("result") or "")[:400]
                if resp.get("ok"):
                    return True
                time.sleep(0.4)
        if not resp.get("ok"):
            msg = str(resp.get("result") or result.message or "")
            if any(h in msg for h in PRECONDITION_HINTS):
                result.needs_escalation = True
                result.escalation_reason = f"{cmd} 缺少前提：{msg[:160]}"
        return bool(resp.get("ok"))

    def _live_entity(self, name: str) -> Optional[Dict[str, Any]]:
        try:
            payload = self.rest.npcs_and_pets()
        except StardewRestError:
            return None
        key = (name or "").strip().lower()
        for ent in list(payload.get("pets") or []) + list(payload.get("npcs") or []):
            nm = str(ent.get("name") or ent.get("display") or "").strip().lower()
            if key and (key in nm or nm in key):
                return ent
        return None

    def _apply_owner(self, wt: WTOutputV2, result: ExecResult) -> ExecResult:
        """到达后归主 LLM 管的步骤（对话/商店/节日…）必须挂起，不能标成完成。"""
        if wt.arrival_action.execution_owner == "escalate_main_llm":
            result.needs_escalation = True
            result.escalation_reason = (
                wt.arrival_action.escalation_reason
                or (wt.needs_escalation or {}).get("reason")
                or "已到达，接下来需要主 LLM 决策"
            )
            result.ok = True
        return result

    # ---------------- 主流程 ----------------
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

        if dest_map and dest_map != self._map(meta):
            if not self._travel(dest_map, result, progress):
                return finish()

        if wt.move_strategy == "track_entity" or (wt.move_strategy == "cross_map_then_track" and entity_name):
            if not self._track(kind, entity_name, result, progress):
                result.needs_escalation = True
                result.escalation_reason = f"到了 {dest_map} 但追不到 {entity_name or '目标实体'}，交主 LLM"
                result.ok = True
                return finish()
            result.ok = self._run_primitive(wt, step, result, progress, target_tile=tile, target_name=entity_name)
            self._apply_owner(wt, result)
            return finish()

        if tile and wt.move_strategy in ("move_to_tile", "cross_map_then_act", "move_to_area"):
            self._walk_to(tile, result, progress)
        result.ok = self._run_primitive(wt, step, result, progress, target_tile=tile)
        self._apply_owner(wt, result)
        return finish()
