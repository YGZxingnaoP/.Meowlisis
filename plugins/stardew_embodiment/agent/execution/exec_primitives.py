# -*- coding: utf-8 -*-
"""执行器原语 mixin：_run_primitive、拾取掉落物、钓点修复。"""
from __future__ import annotations

import json
import time
from typing import Any, Dict, List, Optional, Tuple

from ..rest_client import StardewRestError
from ..schemas_v2 import MacroPlanStep, WTOutputV2
from .exec_types import DIR_NAME, PRECONDITION_HINTS, PRIMITIVE_TO_TOOL, ExecResult, ProgressFn

class ExecutorPrimitivesMixin:
    def _run_primitive(self, wt: WTOutputV2, step: Optional[MacroPlanStep], result: ExecResult,
                       progress: Optional[ProgressFn], target_tile: Optional[Tuple[int, int]] = None,
                       target_name: str = "") -> bool:
        cmd = wt.arrival_action.primitive_cmd
        args = dict(wt.arrival_action.primitive_args or {})

        # 宠物/动物会动：原语发出前用实时索引刷新一次坐标，别用几分钟前的位置去 interact
        if cmd in ("pet_animal", "interact") and target_name and self._map(self._meta()):
            fresh = self._live_pet(target_name)
            if fresh and fresh.get("tile") and (str(fresh.get("map") or "") in ("", self._map(self._meta()))):
                target_tile = tuple(fresh["tile"])
        if cmd == "sleep":
            # 白天体力足不该睡（否则会 sleep→次日→又 sleep，无限循环）
            meta_s = self._meta()
            game_s = meta_s.get("game") or {}
            try:
                clock_s = int(game_s.get("time") or 0)
                energy_s = int((meta_s.get("player") or {}).get("energy") or 0)
            except (TypeError, ValueError):
                clock_s, energy_s = 0, 0
            if 600 <= clock_s < 2000 and energy_s > 40:
                result.needs_escalation = True
                result.escalation_reason = (
                    f"现在是 {clock_s // 100:02d}:{clock_s % 100:02d}、体力 {energy_s}，不是睡觉时间"
                )
                return False
        if cmd == "ship_items":
            # 先由 MD 走到发货箱旁边，再调 ship_items（它内部会用 GoToAny 自己走路）
            if not self._ensure_at_shipping_bin(result, progress):
                return False
            if not str(args.get("item") or "").strip():
                # Mod 契约要求 item；按真实背包补齐（跳过工具）
                meta_s = self._meta()
                items = [str(i.get("name")) for i in (meta_s.get("inventory") or [])
                         if not i.get("is_tool") and int(i.get("count") or 0) > 0]
                shipped = 0
                failed = []
                for name in items:
                    a = self._command("ship_items", {"item": name}, timeout=300.0)
                    result.steps += 1
                    if progress:
                        progress(f"发货 {name}：{str(a.get('result'))[:80]}")
                    if a.get("ok"):
                        shipped += 1
                    else:
                        failed.append(name)
                if shipped:
                    result.action = "ship_items"
                    result.message = f"已把 {shipped} 种物品放进发货箱"
                    if failed:
                        result.message += f"；{len(failed)} 种不能/没放进去：{'、'.join(failed[:8])}"
                    return True
                result.message = "发货箱搬不动；没有可发货物品或全部被拒绝"
                return False
        if cmd in ("explore_mine", "enter_mine", "descend_mine"):
            result.needs_escalation = True
            result.escalation_reason = "矿洞动作由 MineTask 执行（explore_mine 会跑长循环并可能卡死）"
            return False
        if cmd == "explore":
            # 通用“探索/砍树/清理附近”动作：用真实 clear_area，不在 WT 里空转 explore。
            meta = self._meta()
            p = meta.get("player") or {}
            try:
                px, py = int(p.get("tile_x") or 0), int(p.get("tile_y") or 0)
            except (TypeError, ValueError):
                px, py = 0, 0
            ack = self._command("clear_area", {
                "x1": px - 4, "y1": py - 4, "x2": px + 4, "y2": py + 4,
                "include_trees": True,
            }, timeout=600.0)
            result.steps += 1
            result.action = "clear_area"
            result.message = str(ack.get("result") or "")[:400]
            result.ok = bool(ack.get("ok"))
            return result.ok
        if cmd in ("none", ""):
            result.action = "none"
            result.needs_escalation = True
            result.escalation_reason = "WT 给出 none：没有可执行动作，需要主 LLM 重新规划"
            return False
        tool = PRIMITIVE_TO_TOOL.get(cmd)
        if not tool:
            result.needs_escalation = True
            result.escalation_reason = f"未知本地原语 {cmd}"
            return False
        call_args: Dict[str, Any] = {}
        tile = target_tile or (tuple(wt.destination.target_tile) if wt.destination.target_tile else None)
        if cmd == "fish":
            _budget = args.get("casts") or wt.arrival_action.repeat_budget
            if not _budget:
                # 不再固定 5 竿：按离睡觉还剩多少时间估（1 竿≈30 分钟），上限 15
                try:
                    _clock = int((self._meta().get("game") or {}).get("time") or 600)
                except (TypeError, ValueError):
                    _clock = 600
                _budget = max(1, min(15, (2400 - _clock) // 30))
            call_args["casts"] = int(_budget)
            if tile:
                call_args["x"], call_args["y"] = int(tile[0]), int(tile[1])
            if args.get("dir") is not None:
                call_args["direction"] = DIR_NAME.get(int(args["dir"]), "down")
        elif cmd == "refill_can":
            call_args = {}
        elif cmd in ("harvest", "water_crops"):
            call_args["max"] = int(args.get("count") or args.get("max") or 300)
        elif cmd in ("interact", "pet_animal", "collect_forage", "pickup"):
            if cmd == "interact" and target_name and not tile:
                call_args["npc"] = target_name
            elif tile:
                call_args["x"], call_args["y"] = int(tile[0]), int(tile[1])
            elif target_name:
                call_args["npc"] = target_name
        elif cmd == "place_item":
            item = str(args.get("item") or args.get("name") or "")
            if not item:
                result.needs_escalation = True
                result.escalation_reason = "place_item 需要指定物品"
                return False
            call_args["item"] = item
            if tile:
                call_args["x"], call_args["y"] = int(tile[0]), int(tile[1])
            elif args.get("x") is not None and args.get("y") is not None:
                call_args["x"], call_args["y"] = int(args["x"]), int(args["y"])
        elif cmd == "gift_info":
            npc = str(args.get("npc") or target_name or "")
            if npc:
                call_args["npc"] = npc
        elif cmd == "quest_board":
            call_args["accept"] = bool(args.get("accept"))
        elif cmd == "upgrade_tool":
            if args.get("tool"):
                call_args["tool"] = str(args["tool"])
        elif cmd in ("use_tool", "chop_tree", "mine_rock"):
            call_args["tool"] = str(args.get("tool") or ("axe" if cmd == "chop_tree" else "pickaxe" if cmd == "mine_rock" else "hoe"))
            call_args["times"] = int(args.get("times") or (10 if cmd == "chop_tree" else 3 if cmd == "mine_rock" else 1))
            if tile:
                call_args["x"], call_args["y"] = int(tile[0]), int(tile[1])
            elif args.get("x") is not None and args.get("y") is not None:
                call_args["x"], call_args["y"] = int(args["x"]), int(args["y"])
        elif cmd == "plant_seeds":
            seed = str(args.get("seed") or "").strip()
            if not seed:
                meta_s = self._meta()
                for it in (meta_s.get("inventory") or []):
                    nm = str(it.get("name") or "")
                    if int(it.get("category") or 0) == -74 or "种子" in nm:
                        seed = nm
                        break
            if not seed:
                result.needs_escalation = True
                result.escalation_reason = "背包里没有种子，先把种子买到手再种"
                return False
            call_args["seed"] = seed
            for key in ("x1", "y1", "x2", "y2"):
                if args.get(key) is not None:
                    call_args[key] = int(args[key])
            if args.get("max") is not None:
                call_args["max"] = int(args["max"])
        elif cmd in ("ship_item", "ship_items"):
            item = str(args.get("item") or "")
            if not item:
                result.needs_escalation = True
                result.escalation_reason = "出货需要主 LLM 指定具体物品（ship_items 必须带 item）"
                return False
            call_args["item"] = item
            if args.get("count"):
                call_args["count"] = int(args["count"])
        elif cmd == "store_items":
            # 存进箱子：先由 MoveDecision 走到真实箱子旁，再带坐标调用（Mod 不支持内部寻路）
            chest = self._find_chest(self._map(self._meta()))
            if chest is None:
                # 当前地图没箱子：先去有箱子的地图（不自作主张 escalate，否则 LLM 会一直重规划"清背包"）
                for cand in ("Farm", "FarmHouse"):
                    if cand == self._map(self._meta()):
                        continue
                    if progress:
                        progress(f"当前地图没有箱子，先去 {cand}")
                    if not self._travel(cand, result, progress):
                        continue
                    chest = self._find_chest(cand)
                    if chest is not None:
                        break
            if chest is None:
                result.needs_escalation = True
                result.escalation_reason = "农场和农舍都没有箱子：需要主 LLM 决定 craft Chest 或改成 ship_items"
                return False
            if not self._walk_to(chest, result, progress):
                result.message = f"走不到箱子 {chest}"
                return False
            call_args["x"], call_args["y"] = int(chest[0]), int(chest[1])
            if args.get("items"):
                call_args["items"] = str(args["items"])
            if args.get("item"):
                call_args["items"] = str(args["item"])
            if args.get("count"):
                call_args["count"] = int(args["count"])
        elif cmd == "tidy_backpack":
            # tidy_backpack 在 Mod 里会自己走路（内部寻路已禁用），所以这里先走到箱子再存
            chest = self._find_chest(self._map(self._meta()))
            if chest is None:
                for cand in ("Farm", "FarmHouse"):
                    if cand == self._map(self._meta()):
                        continue
                    if progress:
                        progress(f"整理背包需要箱子，先去 {cand}")
                    if not self._travel(cand, result, progress):
                        continue
                    chest = self._find_chest(cand)
                    if chest is not None:
                        break
            if chest is None:
                result.needs_escalation = True
                result.escalation_reason = "农场和农舍都没有箱子，无法整理背包"
                return False
            if not self._walk_to(chest, result, progress):
                result.message = f"走不到箱子 {chest}"
                return False
            tool = "store_items"
            call_args["x"], call_args["y"] = int(chest[0]), int(chest[1])
        elif cmd == "sell":
            if args.get("item"):
                call_args["item"] = str(args["item"])
            if args.get("count"):
                call_args["count"] = int(args["count"])
        elif cmd == "clear_area":
            for key in ("x1", "y1", "x2", "y2"):
                if args.get(key) is not None:
                    call_args[key] = int(args[key])
            if args.get("include_trees"):
                call_args["include_trees"] = True
        elif cmd == "till_area":
            for key in ("x1", "y1", "x2", "y2"):
                if args.get(key) is not None:
                    call_args[key] = int(args[key])
        if progress:
            progress(f"执行 {cmd}（{tool}）")
        farm_cmds = ("harvest", "water_crops", "plant_seeds", "till_area")
        before_farm = dict((self._meta().get("farm") or {})) if cmd in farm_cmds else {}
        resp = self._command(tool, call_args, timeout=900.0)
        result.steps += 1
        result.action = cmd
        result.message = str(resp.get("result") or "")[:400]
        # 哑成功检测：Mod 对"0 株可收/可浇"也会返回成功；农场计数没变就不算完成。
        if resp.get("ok") and cmd in farm_cmds:
            after_farm = dict((self._meta().get("farm") or {}))
            key = {"harvest": "ready", "water_crops": "thirsty",
                   "plant_seeds": "empty_dirt", "till_area": "empty_dirt"}[cmd]
            if int(before_farm.get(key) or 0) == int(after_farm.get(key) or 0):
                result.message = (result.message + f"（农场 {key} 未变化，判定没有实际动作）")[:400]
                result.ok = False
                result.needs_escalation = True
                result.escalation_reason = f"{cmd} 返回成功但 {key} 未变化，可能没有做到；请重新规划"
        # 背包在破障/采集途中被塞满：先存箱子再一次重试，而不是把整步判死
        if not resp.get("ok") and "背包满了" in result.message:
            chest = self._find_chest(self._map(self._meta()))
            if chest is not None:
                if progress:
                    progress(f"背包又满了，先去 {chest} 存一轮再重试")
                if self._walk_to(chest, result, progress):
                    store = self._command("store_items", {"x": int(chest[0]), "y": int(chest[1])}, timeout=300.0)
                    result.steps += 1
                    if progress:
                        progress(f"存箱子：{str(store.get('result'))[:80]}")
                    # 存完东西人已经离开钓位/矿点，必须再走回去，否则重试会被"禁止模组内部寻路"拒掉
                    if tile:
                        self._walk_to(tile, result, progress)
                    resp = self._command(tool, call_args, timeout=900.0)
                    result.steps += 1
                    result.message = str(resp.get("result") or "")[:400]
        if not resp.get("ok") and cmd == "fish" and tile:
            # 真实 spot 对不上时退回"让游戏自己找最近的岸边"
            if progress:
                progress("换自动找钓点再试一次")
            resp = self._command("fish", {"casts": int(call_args.get("casts") or 5)}, timeout=900.0)
            result.steps += 1
            result.message = str(resp.get("result") or "")[:400]
        # 砍树/敲石/割草/清障/收获之后，把散落在周围（半径 8）的掉落物走过去捡干净
        if resp.get("ok") and cmd in ("chop_tree", "mine_rock", "clear_area", "harvest", "collect_forage", "till_area"):
            picked = self._pickup_debris(radius=8, progress=progress)
            if picked:
                result.message = (result.message + f"；随后捡起 {picked} 堆掉落物")[:400]
        meta = self._meta()
        menu = self._complex_menu(meta)
        if menu:
            result.needs_escalation = True
            result.escalation_reason = f"{cmd} 之后弹出了复杂界面 {menu}，交主 LLM 决策"
            return True
        if not resp.get("ok") and cmd in ("pet_animal", "interact") and target_name:
            text0 = str(resp.get("result") or "")
            if "已经摸过" in text0 or "已经聊过" in text0:
                # 每天一次的限制：这不是失败，别重试（否则会在原地来回走）
                result.message = text0[:400]
                result.ok = True
                return True
            # 目标可能刚走开：刷新坐标，必要时再贴近一次，然后重试一次
            again = self._live_pet(target_name)
            if again and again.get("tile") and (str(again.get("map") or "") in ("", self._map(self._meta()))):
                ft = tuple(again["tile"])
                me = self._pos(self._meta())
                if abs(ft[0] - me[0]) + abs(ft[1] - me[1]) > 1:
                    stand = self._adjacent_stand(self._map(self._meta()), ft)
                    if stand:
                        self._walk_to(stand, result, progress)
                retry_args = dict(call_args)
                retry_args["x"], retry_args["y"] = int(ft[0]), int(ft[1])
                if progress:
                    progress(f"{target_name} 位置刷新到 {ft}，重试一次")
                resp = self._command(tool, retry_args, timeout=300.0)
                result.steps += 1
                result.message = str(resp.get("result") or "")[:400]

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

    def _pickup_debris(self, radius: int = 8, max_rounds: int = 40,
                       progress: Optional[ProgressFn] = None) -> int:
        """把 radius 范围内散落的掉落物走过去捡起来（砍树/敲石头/割草之后必备）。

        掉落物坐标来自实时 /world/location 的 debris 列表，移动全部由 MD 驱动；
        走过去游戏自己会捡（不掉落物就结束）。返回捡起的堆数。
        """
        if self.move_v3 is None:
            return 0
        picked = 0
        for _ in range(max_rounds):
            meta = self._meta()
            map_name = self._map(meta)
            me = self._pos(meta)
            try:
                payload = self.rest.location(map_name)
            except StardewRestError:
                return picked
            piles = []
            for d in payload.get("debris") or []:
                try:
                    dx, dy = int(d.get("x")), int(d.get("y"))
                except (TypeError, ValueError):
                    continue
                dist = abs(dx - me[0]) + abs(dy - me[1])
                if dist <= radius:
                    piles.append((dist, (dx, dy)))
            if not piles:
                break
            piles.sort()
            before = len(payload.get("debris") or [])
            target = piles[0][1]
            if progress:
                progress(f"捡掉落物 → {target}（半径 {radius} 内还有 {len(piles)} 堆）")
            self._walk_to(target, result_holder := ExecResult(mode="pickup"), progress)
            try:
                after = len(self.rest.location(map_name).get("debris") or [])
            except StardewRestError:
                after = before
            if after >= before:
                # 这一堆走不到/捡不到：把它排除，避免死循环
                radius = max(1, radius) if picked else radius
                self._blocked_debris = getattr(self, "_blocked_debris", set())
                self._blocked_debris.add(target)
                payload_debris = self.rest.location(map_name).get("debris") or []
                if all((int(d.get("x")), int(d.get("y"))) in self._blocked_debris for d in payload_debris):
                    break
                continue
            picked += before - after
        return picked

    def _repair_fish_tile(self, map_name: str, tile: Tuple[int, int],
                          progress: Optional[ProgressFn]) -> Optional[Tuple[int, int]]:
        """把 WT 给的钓点换成「实时真实可钓、且当前可达」的站位。

        数据导出里的 stand 会过期；这里优先问 Mod 的 fishing_spots（游戏自己算的可钓点），
        再退回世界数据里的 fishing_spots，全部只挑真实坐标，不编造。
        """
        if self.move_v3 is None or self.world is None:
            return None

        def reachable(cand: Tuple[int, int]) -> bool:
            try:
                payload = self.rest.location(map_name)
            except StardewRestError:
                return False
            map_obj = self.move_v3.service.load_map(payload, map_name)
            if map_obj is None:
                return False
            meta = self._meta()
            pl = meta.get("player") or {}
            pos = (int(pl.get("tile_x") or 0), int(pl.get("tile_y") or 0))
            return bool(self.move_v3.service.plan_astar(map_obj, pos, cand, allow_destroy=True, max_break_cost=6))

        # 1) 游戏自己算的可钓点（最准）
        try:
            ack = self.rest.command("fishing_spots", {"radius": 30}, timeout=60.0)
            text = str(ack.get("result") or "")
            start, end = text.find("["), text.rfind("]")
            if ack.get("ok") and start >= 0 and end > start:
                spots = json.loads(text[start:end + 1])
                for spot in spots:
                    cand = (int(spot["x"]), int(spot["y"]))
                    if reachable(cand):
                        if progress:
                            progress(f"钓点改用实时可钓站位 {cand}（离岸 {spot.get('clear')}）")
                        return cand
        except (StardewRestError, ValueError, KeyError):
            pass

        # 2) 退回世界数据（只看可站 + 可达）
        try:
            payload = self.rest.location(map_name)
        except StardewRestError:
            payload = None
        map_obj = self.move_v3.service.load_map(payload or self.world.map_payload(map_name), map_name)
        if map_obj is None:
            return None
        meta = self._meta()
        pl = meta.get("player") or {}
        pos = (int(pl.get("tile_x") or 0), int(pl.get("tile_y") or 0))
        best = None
        for spot in self.world.fishing_spots(map_name) or []:
            stand = spot.get("stand") or []
            if len(stand) != 2:
                continue
            sx, sy = int(stand[0]), int(stand[1])
            if not (0 <= sx < map_obj.width and 0 <= sy < map_obj.height) or not bool(map_obj.passable[sy, sx]):
                continue
            path = self.move_v3.service.plan_astar(map_obj, pos, (sx, sy))
            if not path:
                continue
            cand = (len(path), (sx, sy))
            if best is None or cand[0] < best[0]:
                best = cand
        if best is not None:
            if progress:
                progress(f"钓点改用世界数据里可达的 {best[1]}")
            return best[1]
        return None
