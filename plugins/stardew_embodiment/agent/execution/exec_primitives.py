"""执行器原语 mixin：_run_primitive、拾取掉落物、钓点修复。"""
from __future__ import annotations

import json
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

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
                       target_name: str = "", target_dir: Optional[int] = None) -> bool:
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
        if cmd in ("ship_item", "ship_items"):
            if not self._ensure_at_shipping_bin(result, progress):
                return False
            items = self._resolve_ship_items(step, args)
            if not items:
                meta_inv = (self._meta().get("inventory") or [])
                avail = list(dict.fromkeys(
                    str(i.get("name") or "") for i in meta_inv
                    if not i.get("is_tool") and int(i.get("count") or 0) > 0 and i.get("name")
                ))
                result.needs_escalation = True
                result.escalation_reason = (
                    f"未找到匹配的背包可出货物品（当前非工具物品：{avail[:12]}）；"
                    "请使用 capability=ship_items(items=[...]) 或 ship_all"
                )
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
            if target_dir is not None and int(target_dir) in DIR_NAME:
                call_args["direction"] = DIR_NAME[int(target_dir)]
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
            else:
                result.needs_escalation = True
                result.escalation_reason = (f"{cmd} 没有目标坐标（WT 没给 target_tile）：不能对空气使用工具，"
                                            "请重新规划一个真实目标")
                return False
        elif cmd == "plant_seeds":
            meta_s = self._meta()
            bag_seeds = [
                str(it.get("name") or "")
                for it in (meta_s.get("inventory") or [])
                if int(it.get("count") or 0) > 0 and (
                    int(it.get("category") or 0) == -74
                    or "种子" in str(it.get("name") or "")
                    or "seed" in str(it.get("name") or "").lower()
                )
            ]
            step_seed = str(((step.params or {}).get("seed") if step and isinstance(step.params, dict) else "") or "").strip()
            wt_seed = str(args.get("seed") or "").strip()
            seed = ""
            for cand in (step_seed, wt_seed):
                if cand and any(cand == s or cand in s for s in bag_seeds):
                    seed = next(s for s in bag_seeds if cand == s or cand in s)
                    break
            if not seed and bag_seeds:
                seed = bag_seeds[0]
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
            if not any(k in call_args for k in ("x1", "y1", "x2", "y2")):
                # WT 越界坐标已被置空/没给区域：以玩家为中心清 ±4 格，别把原语直接饿死
                mx, my = self._pos(self._meta())
                call_args.update({"x1": mx - 4, "y1": my - 4, "x2": mx + 4, "y2": my + 4})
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
            before_val = int(before_farm.get(key) or 0)
            after_val = int(after_farm.get(key) or 0)
            already_none = (
                (cmd == "water_crops" and (before_val == 0 or "没有需要浇水的作物" in result.message))
                or (cmd == "harvest" and (before_val == 0 or "没有可以收获的作物" in result.message))
            )
            if before_val == after_val and not already_none:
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
                       progress: Optional[ProgressFn] = None,
                       abort_if: Optional[Callable[[], bool]] = None) -> int:
        """把 radius 范围内散落的掉落物走过去捡起来（砍树/敲石头/割草之后必备）。

        abort_if 返回 True 时立刻放弃捡物（矿洞里怪靠近就先让位给战斗）。
        """
        if self.move_v3 is None:
            return 0
        picked = 0
        for _ in range(max_rounds):
            if abort_if is not None and abort_if():
                if progress:
                    progress("附近有怪，先放弃捡掉落物")
                break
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

    def _resolve_ship_items(self, step: Optional[MacroPlanStep], args: Dict[str, Any]) -> List[str]:
        """解析要出货的真实背包物品：优先 step.params，其次按意图匹配背包，绝不盲信 WT 默认值。"""
        meta = self._meta()
        bag = [
            i for i in (meta.get("inventory") or [])
            if not i.get("is_tool") and int(i.get("count") or 0) > 0 and i.get("name")
        ]
        if not bag:
            return []
        bag_names = list(dict.fromkeys(str(i.get("name") or "") for i in bag))

        def _parse_list(raw: Any) -> List[str]:
            if isinstance(raw, list):
                return [str(x).strip() for x in raw if str(x).strip()]
            if isinstance(raw, str):
                s = raw.replace("，", ",").replace("、", ",").replace("；", ",")
                return [p.strip() for p in s.split(",") if p.strip()]
            return []

        params = (step.params if step and isinstance(step.params, dict) else {}) or {}
        explicit = _parse_list(params.get("items")) + _parse_list(params.get("item"))
        if explicit:
            # 先精确匹配，再允许长度≥2 的子串；避免"石"命中"石头/石英"这类误发货
            exact = [n for n in bag_names if n in explicit]
            if exact:
                return exact
            fuzzy = [n for n in bag_names
                     if any(len(e) >= 2 and e in n for e in explicit)]
            if fuzzy:
                return fuzzy
            # 兜底：保留原样交给 mod 自行匹配，但不把工具名当商品送出去
            tool_names = {str(i.get("name") or "") for i in (meta.get("inventory") or [])
                          if i.get("is_tool")}
            return [e for e in explicit if e not in tool_names]

        intent = str(getattr(step, "intent_text", "") or "")
        picked: List[str] = []
        for it in bag:
            nm = str(it.get("name") or "")
            cat = int(it.get("category") or 0)
            if nm and nm in intent:
                picked.append(nm)
                continue
            if "鱼" in intent and (cat == -4 or "鱼" in nm):
                picked.append(nm)
            elif ("木" in intent or "材料" in intent) and ("木" in nm or cat == -16):
                picked.append(nm)
            elif ("矿" in intent or "石" in intent) and (cat in (-15, -2, -12) or "矿" in nm or "石" in nm):
                picked.append(nm)
            elif ("作物" in intent or "菜" in intent or "果" in intent) and cat in (-75, -79, -80, -81):
                picked.append(nm)
        if picked:
            return list(dict.fromkeys(picked))
        if any(k in intent for k in ("多余", "杂物", "全", "腾", "清空", "出货", "卖")):
            non_seed = [str(i.get("name")) for i in bag if int(i.get("category") or 0) != -74 and "种子" not in str(i.get("name") or "")]
            if non_seed:
                return list(dict.fromkeys(non_seed))

        wt_raw = _parse_list(args.get("items")) + _parse_list(args.get("item"))
        exact = [n for n in bag_names if n in wt_raw]
        if exact:
            return exact
        return [n for n in bag_names if any(len(e) >= 2 and e in n for e in wt_raw)]

    def _repair_fish_tile(self, map_name: str, tile: Tuple[int, int],
                          progress: Optional[ProgressFn]) -> Optional[Tuple[Tuple[int, int], Optional[int]]]:
        """把 WT 给的钓点换成「实时真实可钓、且当前可达」的 (站位, 朝向)。"""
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
                        sdir = int(spot["dir"]) if spot.get("dir") is not None else None
                        if progress:
                            progress(f"钓点改用实时可钓站位 {cand}（朝向 {DIR_NAME.get(sdir, 'auto')}，离岸 {spot.get('clear')}）")
                        return cand, sdir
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
            sdir = int(spot["dir"]) if spot.get("dir") is not None else None
            cand = (len(path), (sx, sy), sdir)
            if best is None or cand[0] < best[0]:
                best = cand
        if best is not None:
            if progress:
                progress(f"钓点改用世界数据里可达的 {best[1]}（朝向 {DIR_NAME.get(best[2], 'auto')}）")
            return best[1], best[2]
        return None
