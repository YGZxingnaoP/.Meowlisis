# -*- coding: utf-8 -*-
"""执行器地点/实体 mixin：箱子、发货箱、矿洞入口、宠物实时位置。"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

from ..rest_client import StardewRestError
from .exec_types import ExecResult, ProgressFn

class ExecutorPlacesMixin:
    def interact_at(self, tile: Tuple[int, int], result: "ExecResult",
                    progress: Optional[ProgressFn] = None) -> bool:
        """通用地图 Action 落地：走到真实邻格，再让 Mod 调游戏自己的 checkAction。

        商店/邮件/电视/矿车/垃圾桶/背包升级等 136 个 Action 前缀都走这一个入口；
        打开菜单后由 controller 的 UI 层处理，不在 executor 里猜界面。
        """
        map_name = self._map(self._meta())
        stand = self._adjacent_stand(map_name, tile)
        if stand is None:
            result.message = f"({tile[0]},{tile[1]}) 旁边没有可站格"
            result.needs_escalation = True
            result.escalation_reason = result.message
            return False
        if not self._walk_to(stand, result, progress):
            return False
        ack = self._command("interact", {"x": int(tile[0]), "y": int(tile[1])}, timeout=60.0)
        result.steps += 1
        result.action = "interact_tile"
        result.message = str(ack.get("result") or "")[:400]
        result.ok = bool(ack.get("ok"))
        return result.ok

    def _ensure_at_shipping_bin(self, result: "ExecResult", progress: Optional[ProgressFn] = None) -> bool:
        """确保人已经站在农场发货箱旁边；全程 MD 驱动。"""
        meta = self._meta()
        if self._map(meta) != "Farm":
            if progress:
                progress("先去农场发货箱")
            if not self._travel("Farm", result, progress):
                return False
            meta = self._meta()
        try:
            payload = self.rest.location("Farm") or {}
        except StardewRestError:
            payload = {}
        bin_tile = None
        for b in payload.get("buildings") or []:
            name = str(b.get("type") or b.get("name") or "").lower()
            if "shipping" in name or "发货" in name:
                try:
                    bin_tile = (int(b.get("x")), int(b.get("y")))
                except (TypeError, ValueError):
                    bin_tile = None
                break
        if bin_tile is None:
            # 发货箱在 Mod 眼里是 Building；实时数据没有就退回对象名里找
            for obj in payload.get("objects") or []:
                if "shipping" in str(obj.get("name") or "").lower():
                    bin_tile = (int(obj.get("x")), int(obj.get("y")))
                    break
        if bin_tile is None:
            result.message = "农场里找不到发货箱（buildings 里没有 ShippingBin）"
            return False
        me = self._pos(meta)
        if abs(bin_tile[0] - me[0]) + abs(bin_tile[1] - me[1]) <= 2:
            return True
        stand = self._adjacent_stand("Farm", bin_tile)
        if stand is None:
            result.message = f"发货箱 {bin_tile} 旁边没有可站格"
            return False
        if not self._walk_to(stand, result, progress):
            result.message = f"走到发货箱 {bin_tile} 失败：{result.message[:80]}"
            return False
        return True

    def _ensure_at_mine_entrance(self, result: "ExecResult", progress: Optional[ProgressFn] = None,
                                 start_level: Any = None) -> bool:
        """确保人已经在矿洞入口（Mine）的真实动作格旁边；全程 MD 驱动。

        真实入口不是回 Mountain 的 Warp（那是出口），而是 tile_properties 里
        Action=Mine / Mine <id> 的动作格；电梯是 Action=MineElevator。
        """
        meta = self._meta()
        cur = self._map(meta)
        if cur.startswith(("UndergroundMine", "MineShaft")):
            return True  # 已经在矿洞里
        if cur != "Mine":
            if progress:
                progress("先去矿洞入口（Mine）")
            if not self._travel("Mine", result, progress):
                return False
            meta = self._meta()
            cur = self._map(meta)
            if cur != "Mine":
                result.message = f"没能到矿洞入口（当前 {cur}）"
                return False
        me = self._pos(meta)
        actions: List[Dict[str, Any]] = []
        if self.world is not None:
            try:
                actions = self.world.tile_properties("Mine", "Action")
            except Exception:  # noqa: BLE001
                actions = []
        if not actions:
            # 静态数据缺失时退回实时地图
            try:
                payload = self.rest.location("Mine") or {}
            except StardewRestError:
                payload = {}
            for tp in payload.get("tile_properties") or []:
                props = tp.get("props") or {}
                if props.get("Action"):
                    actions.append({"x": int(tp.get("x") or 0), "y": int(tp.get("y") or 0),
                                    "value": str(props.get("Action") or "")})
        want_elevator = start_level is not None and int(start_level or 0) > 1
        cands = []
        for a in actions:
            val = str(a.get("value") or "")
            if val.startswith("Minecart"):
                continue
            if want_elevator and val.startswith("MineElevator"):
                cands.append(a)
            elif not want_elevator and val.startswith("Mine") and not val.startswith("MineElevator"):
                cands.append(a)
        if not cands:
            result.message = "Mine 地图里找不到真实的矿洞入口动作格（Action=Mine）"
            return False
        cands.sort(key=lambda a: abs(int(a["x"]) - me[0]) + abs(int(a["y"]) - me[1]))
        entry = (int(cands[0]["x"]), int(cands[0]["y"]))
        if abs(entry[0] - me[0]) + abs(entry[1] - me[1]) > 1:
            stand = self._adjacent_stand("Mine", entry)
            if stand is None:
                result.message = f"矿洞入口 {entry} 旁边没有可站格"
                return False
            if not self._walk_to(stand, result, progress):
                result.message = f"走到矿洞入口 {entry} 失败：{result.message[:80]}"
                return False
        return True

    def _find_chest(self, map_name: str) -> Optional[Tuple[int, int]]:
        """从实时地图里找最近的箱子（不编坐标）。"""
        try:
            payload = self.rest.location(map_name)
        except StardewRestError:
            payload = None
        if not payload:
            return None
        meta = self._meta()
        pl = meta.get("player") or {}
        pos = (int(pl.get("tile_x") or 0), int(pl.get("tile_y") or 0))
        best = None
        for obj in payload.get("objects") or []:
            if str(obj.get("name")) not in ("Chest", "Stone Chest", "Big Chest"):
                continue
            tile = (int(obj.get("x") or 0), int(obj.get("y") or 0))
            d = abs(tile[0] - pos[0]) + abs(tile[1] - pos[1])
            if best is None or d < best[0]:
                best = (d, tile)
        return best[1] if best else None

    def _live_pet(self, name: str = "") -> Optional[Dict[str, Any]]:
        """从实时 /world/npcs_and_pets 里取宠物/动物的真实位置（地图 + 坐标），不编造。"""
        try:
            data = self.rest.npcs_and_pets()
        except StardewRestError:
            return None
        pets = list(data.get("pets") or []) + [n for n in (data.get("npcs") or []) if n.get("animal")]
        if not pets:
            return None
        chosen = None
        if name:
            for p in pets:
                if str(p.get("name") or "") == name or str(p.get("display") or "") == name:
                    chosen = p
                    break
        chosen = chosen or pets[0]
        pos = chosen.get("position") or chosen.get("pos") or []
        if len(pos) != 2:
            return None
        return {"map": str(chosen.get("map") or ""), "tile": (int(pos[0]), int(pos[1])),
                "name": str(chosen.get("name") or "")}
