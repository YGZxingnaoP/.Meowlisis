"""执行器原语 mixin：_run_primitive、拾取掉落物、钓点修复。"""
from __future__ import annotations

import json
import time
from typing import Any, Dict, List, Optional, Tuple

from ..rest_client import StardewRestError
from ..schemas_v2 import MacroPlanStep, WTOutputV2
from .exec_types import DIR_NAME, PRECONDITION_HINTS, PRIMITIVE_TO_TOOL, ExecResult, ProgressFn

def _as_bool(value: Any) -> Optional[bool]:
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("true", "1", "yes"):
            return True
        if lowered in ("false", "0", "no"):
            return False
    return None

class ExecutorPrimitivesMixin:
    def _has_tool(self, token: str) -> bool:
        """背包里是否真的有该工具（只看 is_tool 条目，按工具类型名匹配）。"""
        meta = self._meta()
        for it in meta.get("inventory") or []:
            if not it.get("is_tool"):
                continue
            name = str(it.get("name") or "").lower()
            if token == "axe" and "斧" in name:
                return True
            if token == "pickaxe" and "镐" in name:
                return True
            if token == "fishingrod" and ("鱼竿" in name or "rod" in name):
                return True
            if token == "wateringcan" and ("喷壶" in name or "水壶" in name):
                return True
            if token == "scythe" and "镰刀" in name:
                return True
        return False

    def _run_primitive(self, wt: WTOutputV2, step: Optional[MacroPlanStep], result: ExecResult,
                       progress: Optional[ProgressFn], target_tile: Optional[Tuple[int, int]] = None,
                       target_name: str = "") -> bool:
        """执行 WT 下发的本地原语并诚实报告失败。"""
        cmd = wt.arrival_action.primitive_cmd
        args = dict(wt.arrival_action.primitive_args or {})

        if cmd in ("pet_animal", "interact") and target_name and self._map(self._meta()):
            fresh = self._live_pet(target_name)
            if fresh and fresh.get("tile") and (str(fresh.get("map") or "") in ("", self._map(self._meta()))):
                target_tile = tuple(fresh["tile"])
        if cmd == "sleep":
            meta_s = self._meta()
            game_s = meta_s.get("game") or {}
            try:
                clock_s = int(game_s["time"])
                energy_s = int((meta_s.get("player") or {})["energy"])
            except (KeyError, TypeError, ValueError) as exc:
                result.needs_escalation = True
                result.escalation_reason = f"读取时间/体力失败，拒绝做不可逆的睡觉动作：{exc}"
                return False
            if 600 <= clock_s < 2000 and energy_s > 40:
                result.needs_escalation = True
                result.escalation_reason = (
                    f"现在是 {clock_s // 100:02d}:{clock_s % 100:02d}、体力 {energy_s}，不是睡觉时间"
                )
                return False
        if cmd == "ship_items":
            if not self._ensure_at_shipping_bin(result, progress):
                return False
            item = str(args.get("item") or "").strip()
            items = [str(x) for x in (args.get("items") or []) if str(x).strip()] if isinstance(args.get("items"), list) else []
            if item:
                items.append(item)
            if not items:
                result.needs_escalation = True
                result.escalation_reason = "ship_items 必须由主 LLM/WT 明确指定物品；禁止自动清空整个背包"
                return False
            failed = []
            shipped = 0
            for name in items:
                ack = self._command("ship_items", {"item": name}, timeout=300.0)
                result.steps += 1
                if progress:
                    progress(f"发货 {name}：{str(ack.get('result'))[:80]}")
                if ack.get("ok"):
                    shipped += 1
                else:
                    failed.append(f"{name}:{str(ack.get('result') or '')[:60]}")
            result.action = "ship_items"
            if failed:
                result.ok = False
                result.needs_escalation = True
                result.message = f"已放进 {shipped}/{len(items)} 种；失败：{'；'.join(failed)[:300]}"
                result.escalation_reason = f"发货部分失败：{'；'.join(failed)[:300]}"
                return False
            result.ok = True
            result.message = f"已把 {shipped} 种物品放进发货箱"
            return True
        if cmd in ("explore_mine", "enter_mine", "descend_mine"):
            result.needs_escalation = True
            result.escalation_reason = "矿洞动作由 MineTask 执行（explore_mine 会跑长循环并可能卡死）"
            return False
        if cmd == "explore":
            if not target_tile:
                result.needs_escalation = True
                result.escalation_reason = "explore 需要 WT 给出明确的巡游落点；执行器不替模型决定去哪儿"
                return False
            if progress:
                progress(f"安全巡游到 {target_tile}（绝不破坏树木/石头）")
            if not self._walk_to(target_tile, result, progress):
                result.needs_escalation = True
                result.escalation_reason = f"无法走到巡游落点 {target_tile}"
                return False
            result.steps += 1
            result.action = "explore"
            result.message = f"已安全走到 {target_tile} 并观察周边（未进行任何破坏性动作）"
            result.ok = True
            return True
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
            if cmd == "interact" and step is not None and getattr(getattr(step, "target_hint", None), "kind", "") == "tv":
                intent_s = str(getattr(step, "intent_text", "") or "")
                # WT 显式给出的频道优先，其次才按意图文本猜
                channel = str(args.get("channel") or "").strip()
                if channel not in ("Weather", "Fortune", "Program"):
                    channel = "Fortune" if any(k in intent_s for k in ("运势", "幸运", "占卜")) else (
                        "Program" if any(k in intent_s for k in ("烹饪", "钓鱼", "节目", "教学", "重播")) else "Weather"
                    )
                tool = "watch_tv"
                call_args = {"channel": channel}
            elif cmd == "interact" and target_name and not tile:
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
            cur_m = self._map(self._meta())
            chest = self._find_chest(cur_m)
            if chest is None:
                result.needs_escalation = True
                result.escalation_reason = "当前地图没有箱子；需要主 LLM 决定去别处找箱子还是改出货"
                return False
            stand = self._adjacent_stand(cur_m, chest) or chest
            if not self._walk_to(stand, result, progress):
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
            cur_m = self._map(self._meta())
            chest = self._find_chest(cur_m)
            if chest is None:
                result.needs_escalation = True
                result.escalation_reason = "当前地图没有箱子，无法整理背包"
                return False
            stand = self._adjacent_stand(cur_m, chest) or chest
            if not self._walk_to(stand, result, progress):
                result.message = f"走不到箱子 {chest}"
                return False
            tool = "tidy_backpack"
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
            if "include_trees" in args:
                strict = _as_bool(args.get("include_trees"))
                if strict is None:
                    result.needs_escalation = True
                    result.escalation_reason = f"include_trees 不是合法布尔值：{args.get('include_trees')!r}"
                    return False
                call_args["include_trees"] = strict
            else:
                call_args["include_trees"] = False
        elif cmd == "till_area":
            for key in ("x1", "y1", "x2", "y2"):
                if args.get(key) is not None:
                    call_args[key] = int(args[key])
        if progress:
            progress(f"执行 {cmd}（{tool}）")
        required_tool = {"chop_tree": "axe", "mine_rock": "pickaxe", "fish": "fishingrod", "refill_can": "wateringcan"}.get(cmd)
        if required_tool and not self._has_tool(required_tool):
            result.needs_escalation = True
            result.escalation_reason = f"背包里没有 {required_tool}，无法执行 {cmd}"
            return False
        farm_cmds = ("harvest", "water_crops", "plant_seeds", "till_area")
        before_farm = dict((self._meta().get("farm") or {})) if cmd in farm_cmds else {}
        resp = self._command(tool, call_args, timeout=900.0)
        result.steps += 1
        result.action = cmd
        result.message = str(resp.get("result") or "")[:400]
        if resp.get("ok") and cmd in farm_cmds:
            after_farm = dict((self._meta().get("farm") or {}))
            key = {"harvest": "ready", "water_crops": "thirsty",
                   "plant_seeds": "empty_dirt", "till_area": "empty_dirt"}[cmd]
            if int(before_farm.get(key) or 0) == int(after_farm.get(key) or 0):
                result.message = (result.message + f"（农场 {key} 未变化，判定没有实际动作）")[:400]
                result.ok = False
                result.needs_escalation = True
                result.escalation_reason = f"{cmd} 返回成功但 {key} 未变化，可能没有做到；请重新规划"
                return False
        if not resp.get("ok") and "背包满了" in result.message:
            result.needs_escalation = True
            result.escalation_reason = "背包满了，原语无法继续；由主 LLM 决定存箱/出货/丢弃，本地不擅自整理"
            return False
        if resp.get("ok") and cmd in ("chop_tree", "mine_rock", "clear_area", "harvest", "collect_forage", "till_area"):
            picked = self._pickup_debris(radius=8, progress=progress)
            if picked:
                result.message = (result.message + f"；随后捡起 {picked} 堆掉落物")[:400]
        meta = self._meta()
        menu = self._complex_menu(meta)
        if menu:
            result.ok = True
            result.needs_escalation = False
            result.message = (result.message + f"（已打开 {menu}，由界面层处理）")[:400]
            return True
        if not resp.get("ok") and cmd in ("pet_animal", "interact") and target_name:
            text0 = str(resp.get("result") or "")
            if "已经摸过" in text0 or "已经聊过" in text0:
                result.message = text0[:400]
                result.ok = True
                return True
        if not resp.get("ok"):
            msg = str(resp.get("result") or result.message or "")
            result.needs_escalation = True
            result.escalation_reason = f"{cmd} 执行失败：{msg[:200]}"
        return bool(resp.get("ok"))

    def _pickup_debris(self, radius: int = 8, max_rounds: int = 40,
                       progress: Optional[ProgressFn] = None) -> int:
        """把 radius 范围内散落的掉落物走过去捡起来（砍树/敲石头/割草之后必备）。"""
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
        """把 WT 给的钓点换成「实时真实可钓、且当前可达」的站位。"""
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
