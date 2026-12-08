"""MD 驱动的跨图与贴身导航（彻底不用模组内部寻路）。"""
from __future__ import annotations

import time
from typing import Any, Dict, List, Optional, Tuple

from .move_decision_v3 import DIR_VEC, MoveDecisionRunnerV3, MoveDecisionV3Service
from .rest_client import StardewRestClient, StardewRestError
from .world_data import WorldData

class TravelMD:
    def __init__(self, rest: StardewRestClient, world: WorldData,
                 service: MoveDecisionV3Service, runner: MoveDecisionRunnerV3) -> None:
        self.rest = rest
        self.world = world
        self.service = service
        self.runner = runner

    @staticmethod
    def _where(meta: Dict[str, Any]) -> Tuple[str, Tuple[int, int]]:
        pl = meta.get("player") or {}
        return str(pl.get("location") or ""), (int(pl.get("tile_x") or 0), int(pl.get("tile_y") or 0))

    def _meta(self) -> Dict[str, Any]:
        return dict((self.rest.state().get("meta") or {}))

    def _player(self) -> Dict[str, Any]:
        return dict((self._meta().get("player") or {}))

    def _scene(self) -> Tuple[str, str, Tuple[int, int], bool]:
        """(玩家地图, Game1 渲染地图, 玩家格, 是否正在切图)。"""
        p = self._player()
        return (
            str(p.get("location") or ""),
            str(p.get("render_location") or ""),
            (int(p.get("tile_x") or 0), int(p.get("tile_y") or 0)),
            bool(p.get("is_warping")),
        )

    def _wait_scene(self, timeout: float = 12.0) -> Tuple[str, str, Tuple[int, int], bool]:
        """等到 isWarping/fade/locationRequest 全部清零（或超时），返回最后一次快照。"""
        deadline = time.time() + timeout
        snap = self._scene()
        while time.time() < deadline:
            loc, render, pos, warping = self._scene()
            snap = (loc, render, pos, warping)
            if not warping:
                return snap
            time.sleep(0.15)
        return snap

    def _ensure_clean(self) -> Dict[str, Any]:
        """player.location 与 Game1.currentLocation 不一致时自愈（让渲染跟着玩家走）。"""
        loc, render, pos, warping = self._scene()
        if warping:
            loc, render, pos, warping = self._wait_scene(12.0)
        if warping:
            return {"ok": False, "reason": f"场景一直在切换（玩家={loc} 渲染={render}）"}
        if loc and render and loc != render:
            try:
                ack = self.rest.command("cross_warp", {"x": 0, "y": 0, "heal": True}, timeout=180.0)
            except StardewRestError as exc:
                return {"ok": False, "reason": f"场景错位（玩家={loc} 渲染={render}）自愈异常：{exc}"}
            loc2, render2, _pos2, warping2 = self._wait_scene(20.0)
            if warping2 or (loc2 and render2 and loc2 != render2):
                return {"ok": False,
                        "reason": f"场景错位未能自愈：玩家={loc2} 渲染={render2}；{ack.get('result')}"}
            if not ack.get("ok"):
                return {"ok": False, "reason": f"场景错位自愈失败：{ack.get('result')}"}
            return {"ok": True, "reason": "healed", "detail": str(ack.get("result") or "")}
        return {"ok": True, "reason": "clean"}

    def _live_map(self, name: str):
        try:
            payload = self.rest.location_cached(name, 5.0)
        except StardewRestError:
            payload = None
        if payload is None:
            payload = self.world.map_payload(name)
        return self.service.load_map(payload, name) if payload else None

    def _clear_ui(self) -> bool:
        """清掉挡路的界面/剧情事件；返回是否已经能自由行动。"""
        for _ in range(4):
            meta = self._meta()
            p = meta.get("player") or {}
            menu = meta.get("menu") or {}
            event = bool(p.get("event_up"))
            if not event and not menu.get("type"):
                return True
            if event:
                try:
                    ack = self.rest.command("skip_event", {}, timeout=120.0)
                except StardewRestError:
                    return False
                if "成功" not in str(ack.get("result") or ""):
                    return False
            if menu.get("type"):
                try:
                    ack = self.rest.command("close_menu", {}, timeout=60.0)
                except StardewRestError:
                    return False
                if "skip_event" in str(ack.get("result") or ""):
                    try:
                        self.rest.command("skip_event", {}, timeout=120.0)
                    except StardewRestError:
                        pass
            time.sleep(0.4)
        meta = self._meta()
        p = meta.get("player") or {}
        menu = meta.get("menu") or {}
        return not p.get("event_up") and not (menu.get("type"))

    def stand_adjacent(self, target: Tuple[int, int], map_name: str = "") -> Dict[str, Any]:
        loc, pos = self._where(self._meta())
        name = map_name or loc
        map_obj = self._live_map(name)
        if map_obj is None:
            return {"ok": False, "reason": f"无地图数据 {name}"}
        if abs(pos[0] - target[0]) + abs(pos[1] - target[1]) == 1:
            return {"ok": True, "reason": "already_adjacent", "pos": pos}
        stands: List[Tuple[int, int]] = []
        for d, (dx, dy) in DIR_VEC.items():
            t = (target[0] + dx, target[1] + dy)
            if 0 <= t[0] < map_obj.width and 0 <= t[1] < map_obj.height and bool(map_obj.passable[t[1], t[0]]):
                stands.append(t)
        if not stands:
            return {"ok": False, "reason": f"({target[0]},{target[1]}) 四邻无可站格"}
        stands.sort(key=lambda t: abs(t[0] - pos[0]) + abs(t[1] - pos[1]))
        for stand in stands[:3]:
            res = self.runner.walk(map_obj, stand, goal=stand, allow_destroy=True, max_break_cost=4)
            if res.get("ok"):
                return {"ok": True, "reason": "arrived", "pos": stand, "result": res}
        return {"ok": False, "reason": "md_walk_failed"}

    def travel(self, dest_map: str, max_legs: int = 10) -> Dict[str, Any]:
        if not dest_map:
            return {"ok": False, "reason": "缺少目标地图"}
        legs: List[str] = []
        healed: List[str] = []
        degraded = False
        try:
            cur_map0 = str(self._scene()[0])
        except Exception:
            cur_map0 = ""
        if cur_map0.startswith(("UndergroundMine", "MineShaft")) and not str(dest_map).startswith(("UndergroundMine", "MineShaft")):
            try:
                leave = self.rest.command("leave_mine", {}, timeout=300.0)
            except Exception as exc:
                return {"ok": False, "reason": f"离开矿洞调用失败：{exc}", "legs": legs,
                        "degraded": degraded, "healed": healed}
            if not leave.get("ok"):
                return {"ok": False, "reason": f"离开矿洞失败：{str(leave.get('result'))[:120]}",
                        "legs": legs, "degraded": degraded, "healed": healed}
            legs.append(f"{cur_map0}->地面 leave_mine")

        locked_route: List[Dict[str, Any]] = []
        try:
            locked_route = list(self.world.route(str(self._scene()[0]), dest_map) or [])
        except Exception:
            locked_route = []
        hop_idx = 0
        for _ in range(max_legs):
            if not self._clear_ui():
                return {"ok": False, "reason": "有剧情事件/界面挡着，清不掉（先处理剧情再走）",
                        "legs": legs, "degraded": degraded, "healed": healed}
            clean = self._ensure_clean()
            if not clean.get("ok"):
                return {"ok": False, "reason": clean.get("reason"), "legs": legs,
                        "degraded": degraded, "healed": healed, "dirty": True}
            if clean.get("reason") == "healed":
                healed.append(str(clean.get("detail") or "场景错位已自愈"))

            loc, render, pos, _warping = self._scene()
            if loc == dest_map:
                if render and render != loc:
                    return {"ok": False, "reason": f"已到 {dest_map}，但渲染地图还是 {render}",
                            "legs": legs, "degraded": degraded, "healed": healed, "dirty": True}
                return {"ok": True, "reason": "arrived", "legs": legs, "pos": pos,
                        "render": render, "degraded": degraded, "healed": healed}

            while locked_route and hop_idx < len(locked_route) and str(locked_route[hop_idx].get("from")) != loc:
                nxt = next((i for i in range(hop_idx, len(locked_route))
                            if str(locked_route[i].get("from")) == loc), None)
                if nxt is None:
                    try:
                        locked_route = list(self.world.route(loc, dest_map) or [])
                    except Exception:
                        locked_route = []
                    hop_idx = 0
                    break
                hop_idx = nxt
            if locked_route and hop_idx < len(locked_route):
                hop = locked_route[hop_idx]
            else:
                hop = self._next_hop(loc, dest_map)
            if hop is None:
                return {"ok": False, "reason": f"没有从 {loc} 到 {dest_map} 的真实路线",
                        "legs": legs, "degraded": degraded, "healed": healed}
            map_obj = self._live_map(loc)
            if map_obj is None:
                return {"ok": False, "reason": f"无地图数据 {loc}", "legs": legs,
                        "degraded": degraded, "healed": healed}
            entry_info = self._entry_info(loc, hop["to"], map_obj)
            if entry_info is None:
                return {"ok": False, "reason": f"{loc} 找不到通往 {hop['to']} 的真实入口",
                        "legs": legs, "degraded": degraded, "healed": healed}
            entry = (int(entry_info["x"]), int(entry_info["y"]))
            is_door = str(entry_info.get("kind") or "") == "building_door"
            if is_door:
                fixed = self._absolute_door(loc, str(hop["to"]))
                if fixed is not None:
                    entry = fixed
                    entry_info = dict(entry_info)
                    entry_info["x"], entry_info["y"] = fixed

            if is_door:
                stand = None
                for cand in self._door_stands(map_obj, entry, pos):
                    if self.service.plan_astar(map_obj, pos, cand, allow_destroy=True, max_break_cost=14):
                        stand = cand
                        break
                if stand is None:
                    return {"ok": False,
                            "reason": f"建筑门 {entry} 周围没有 A* 可达的站位（起点 {pos}）",
                            "legs": legs, "degraded": degraded, "healed": healed}
                plan = {"ok": True, "target": stand, "degraded": stand != entry}
            else:
                plan = self._plan_walk(map_obj, entry, pos)
            if not plan.get("ok"):
                return {"ok": False, "reason": plan.get("reason"), "legs": legs,
                        "degraded": degraded, "healed": healed}
            walk_target = plan["target"]
            if plan.get("degraded"):
                degraded = True
                legs.append(f"注意：入口 {entry} 的贴边格走不到，退到最近可达内侧格 {walk_target}（degraded）")

            res = self._walk_leg(map_obj, walk_target, loc, hop["to"], legs, healed)
            if res.get("auto"):
                if res.get("ok"):
                    continue
                return {"ok": False, "reason": res.get("reason"), "legs": legs,
                        "degraded": degraded, "healed": healed, "dirty": res.get("dirty", False)}
            if not res.get("ok"):
                alt = self._reachable_near(map_obj, entry, pos, radius=9, min_dist=2)
                if alt is None or alt == walk_target:
                    alt = self._reachable_near(map_obj, entry, pos, radius=12)
                if alt is None or alt == walk_target:
                    return {"ok": False,
                            "reason": f"MD 没能走到入口 {entry}（站位 {walk_target}）：{res.get('reason')}",
                            "legs": legs, "degraded": degraded, "healed": healed}
                degraded = True
                walk_target = alt
                res = self._walk_leg(map_obj, alt, loc, hop["to"], legs, healed)
                if res.get("auto"):
                    if res.get("ok"):
                        continue
                    return {"ok": False, "reason": res.get("reason"), "legs": legs,
                            "degraded": degraded, "healed": healed, "dirty": res.get("dirty", False)}
                if not res.get("ok"):
                    return {"ok": False,
                            "reason": f"MD 退到内侧格 {alt} 仍走不到：{res.get('reason')}",
                            "legs": legs, "degraded": degraded, "healed": healed}

            args: Dict[str, Any] = {"x": entry[0], "y": entry[1], "target": str(hop["to"])}
            if int(entry_info.get("to_x") or -1) >= 0:
                args["target_x"] = int(entry_info["to_x"])
            if int(entry_info.get("to_y") or -1) >= 0:
                args["target_y"] = int(entry_info["to_y"])
            try:
                ack = self.rest.command("cross_warp", args, timeout=180.0)
            except StardewRestError as exc:
                return {"ok": False, "reason": f"cross_warp 异常：{exc}", "legs": legs,
                        "degraded": degraded, "healed": healed}
            loc3, render3, _pos3, warping3 = self._wait_scene(25.0)
            if warping3:
                return {"ok": False, "reason": f"cross_warp 后场景仍在切换（玩家={loc3} 渲染={render3}）",
                        "legs": legs, "degraded": degraded, "healed": healed}
            if not ack.get("ok") and not (loc3 == render3 == hop["to"]):
                return {"ok": False, "reason": f"cross_warp 失败：{ack.get('result')}",
                        "legs": legs, "degraded": degraded, "healed": healed}
            if loc3 and render3 and loc3 != render3:
                return {"ok": False, "reason": f"cross_warp 后场景错位：玩家={loc3} 渲染={render3}",
                        "legs": legs, "degraded": degraded, "healed": healed, "dirty": True}
            if loc3 != hop["to"]:
                return {"ok": False,
                        "reason": f"cross_warp 后到了 {loc3}，不是 {hop['to']}；{ack.get('result')}",
                        "legs": legs, "degraded": degraded, "healed": healed}
            legs.append(f"{loc}->{loc3} cross_warp@{entry} 站位{walk_target} 渲染={render3}")
        return {"ok": False, "reason": "超过最大换图段数", "legs": legs,
                "degraded": degraded, "healed": healed}

    def _walk_leg(self, map_obj: Any, target: Tuple[int, int], start_loc: str, want: str,
                  legs: List[str], healed: List[str]) -> Dict[str, Any]:
        """走一段；auto=True 表示走进入口后游戏自己换了图（结果见 _check_auto_warp）。"""
        res = self.runner.walk(map_obj, target, goal=target, allow_destroy=True, max_break_cost=4)
        after = self._wait_scene(12.0)
        if after[0] and after[0] != start_loc:
            handled = self._check_auto_warp(start_loc, want, after, legs, healed)
            handled["auto"] = True
            return handled
        if not res.get("ok"):
            meta = self._meta()
            p = meta.get("player") or {}
            menu = meta.get("menu") or {}
            if (p.get("event_up") or menu.get("type")) and self._clear_ui():
                res = self.runner.walk(map_obj, target, goal=target, allow_destroy=True, max_break_cost=4)
                after = self._wait_scene(12.0)
                if after[0] and after[0] != start_loc:
                    handled = self._check_auto_warp(start_loc, want, after, legs, healed)
                    handled["auto"] = True
                    return handled
        return {"ok": bool(res.get("ok")), "auto": False,
                "reason": str(res.get("reason") or ""), "res": res}

    def _check_auto_warp(self, from_map: str, want: str, snap: Tuple[str, str, Tuple[int, int], bool],
                         legs: List[str], healed: List[str]) -> Dict[str, Any]:
        """走进入口后游戏自己换了图：校验渲染一致，并检查是不是走到了期望的邻居。"""
        loc, render, pos, warping = snap
        if warping:
            loc, render, pos, warping = self._wait_scene(15.0)
        if render and render != loc:
            try:
                ack = self.rest.command("cross_warp", {"x": 0, "y": 0, "heal": True}, timeout=180.0)
            except StardewRestError as exc:
                return {"ok": False, "reason": f"自动换图后场景错位（玩家={loc} 渲染={render}）自愈异常：{exc}"}
            loc, render, pos, _ = self._wait_scene(20.0)
            if render and render != loc:
                return {"ok": False, "dirty": True,
                        "reason": f"自动换图后场景错位未能自愈：玩家={loc} 渲染={render}；{ack.get('result')}"}
            healed.append(str(ack.get("result") or "自动换图后场景错位已自愈"))
        if loc != want:
            legs.append(f"{from_map}->{loc} 自动换图（本想走 {want}，交给下一段重新规划）")
        else:
            legs.append(f"{from_map}->{loc} 走进入口自动换图（渲染={render}，位置={pos}）")
        return {"ok": True}

    def _next_hop(self, src: str, dst: str) -> Optional[Dict[str, Any]]:
        try:
            route = self.world.route(src, dst)
        except Exception:
            route = None
        if not route:
            return None
        return route[0]

    def _entry_info(self, src: str, dst: str, map_obj: Any = None) -> Optional[Dict[str, Any]]:
        """src 地图上通往 dst 的真实入口。"""
        payload = getattr(map_obj, "source_payload", None) or {}
        for w in payload.get("warps") or []:
            try:
                if str(w.get("target") or "") == dst:
                    return {"kind": "warp", "x": int(w.get("x") or 0), "y": int(w.get("y") or 0),
                            "to": dst, "to_x": int(w.get("target_x") or -1),
                            "to_y": int(w.get("target_y") or -1)}
            except (TypeError, ValueError):
                continue
        for b in payload.get("buildings") or []:
            try:
                if str(b.get("indoors") or "") == dst and int(b.get("door_x") or -1) >= 0:
                    return {"kind": "building_door", "x": int(b["door_x"]), "y": int(b["door_y"]),
                            "to": dst, "to_x": -1, "to_y": -1}
            except (TypeError, ValueError):
                continue
        try:
            portals = self.world.portal_tiles(src) or {}
        except Exception:
            return None
        for tile, info in portals.items():
            if str(info.get("to") or "") == dst:
                out = dict(info)
                out["x"], out["y"] = int(tile[0]), int(tile[1])
                return out
        return None

    def _absolute_door(self, map_name: str, indoors: str) -> Optional[Tuple[int, int]]:
        """用实时 buildings 数据把"门偏移"换算成绝对格：门 = 建筑原点 + (door_x, door_y)。"""
        try:
            payload = self.rest.location_cached(map_name, 5.0)
        except StardewRestError:
            return None
        for b in payload.get("buildings") or []:
            if str(b.get("indoors") or "") != indoors:
                continue
            dx, dy = int(b.get("door_x") or -1), int(b.get("door_y") or -1)
            if dx < 0 or dy < 0:
                continue
            return (int(b.get("x") or 0) + dx, int(b.get("y") or 0) + dy)
        return None

    def _door_stands(self, map_obj: Any, door: Tuple[int, int],
                     pos: Tuple[int, int]) -> List[Tuple[int, int]]:
        """建筑门可站位置候选：门下方优先（星露谷房子门朝下），再左右，再上方。"""
        dx, dy = door
        raw = [(dx, dy + 1), (dx - 1, dy + 1), (dx + 1, dy + 1), (dx - 1, dy), (dx + 1, dy), (dx, dy - 1)]
        out: List[Tuple[int, int]] = []
        for tx, ty in raw:
            if 0 <= tx < map_obj.width and 0 <= ty < map_obj.height and bool(map_obj.passable[ty, tx]):
                out.append((tx, ty))
        if pos in out:
            out.remove(pos)
            out.insert(0, pos)
        return out

    def _plan_walk(self, map_obj: Any, entry: Tuple[int, int],
                   pos: Tuple[int, int]) -> Dict[str, Any]:
        """决定 MD 走到哪一格：入口可站就走入口；否则贴边格；都不行才退到最近可达内侧格。"""
        w, h = map_obj.width, map_obj.height
        entry_in = 0 <= entry[0] < w and 0 <= entry[1] < h
        entry_walkable = entry_in and bool(map_obj.passable[entry[1], entry[0]])
        if entry_walkable and self.service.plan_astar(map_obj, pos, entry, allow_destroy=True, max_break_cost=4):
            return {"ok": True, "target": entry, "degraded": False}
        adj = self._approach_tile(map_obj, entry, pos)
        if adj is not None and self.service.plan_astar(map_obj, pos, adj, allow_destroy=True, max_break_cost=4):
            return {"ok": True, "target": adj, "degraded": False}
        near = self._reachable_near(map_obj, entry, pos, radius=9)
        if near is not None:
            return {"ok": True, "target": near, "degraded": True}
        return {"ok": False, "reason": f"入口 {entry} 周围没有 A* 可达的站位（起点 {pos}）"}

    def _reachable_near(self, map_obj: Any, entry: Tuple[int, int], pos: Tuple[int, int],
                        radius: int = 9, min_dist: int = 1) -> Optional[Tuple[int, int]]:
        """离入口最近、且 A* 从当前位置真的可达的格（用于贴边格走不到时的替代站位）。"""
        cands = []
        for dy in range(-radius, radius + 1):
            for dx in range(-radius, radius + 1):
                dist = abs(dx) + abs(dy)
                if dist < min_dist:
                    continue
                t = (entry[0] + dx, entry[1] + dy)
                if not (0 <= t[0] < map_obj.width and 0 <= t[1] < map_obj.height):
                    continue
                if not bool(map_obj.passable[t[1], t[0]]):
                    continue
                cands.append((dist, t))
        cands.sort()
        for _d, t in cands[:40]:
            if self.service.plan_astar(map_obj, pos, t, allow_destroy=True, max_break_cost=4):
                return t
        return None

    @staticmethod
    def _approach_tile(map_obj: Any, entry: Tuple[int, int], pos: Tuple[int, int]) -> Optional[Tuple[int, int]]:
        """入口若在图外/不可站，就取朝入口方向、贴边的可站格。"""
        if 0 <= entry[0] < map_obj.width and 0 <= entry[1] < map_obj.height and bool(map_obj.passable[entry[1], entry[0]]):
            return entry
        best = None
        for d, (dx, dy) in DIR_VEC.items():
            t = (entry[0] + dx, entry[1] + dy)
            if not (0 <= t[0] < map_obj.width and 0 <= t[1] < map_obj.height):
                continue
            if not bool(map_obj.passable[t[1], t[0]]):
                continue
            score = abs(t[0] - pos[0]) + abs(t[1] - pos[1])
            if best is None or score < best[0]:
                best = (score, t)
        return best[1] if best else None
