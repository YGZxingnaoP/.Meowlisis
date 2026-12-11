"""规划 mixin：状态简报、主 LLM 宏计划请求/校验/兜底、时间窗、接地描述与升级。"""
from __future__ import annotations

import concurrent.futures
import json
import time
from typing import Any, Dict, List, Optional

from ..executor_v2 import ExecResult
from ..game_clock import clock_minutes, parse_window, time_brief
from ..grounding.wt_taxonomy import VALID_TARGET_KINDS
from ..rest_client import StardewRestError
from ..social.mp_sync import get_mp_sync
from ..schemas_v2 import (
    MacroPlanResponse,
    MacroPlanStep,
    TargetHint,
    parse_strict_macro_response,
)

from .affordances import build_capabilities
from .ctl_base import MINE_INTERIOR_RE

MAIN_LLM_TIMEOUT_SEC = 45.0
TARGET_KIND_ENUM = "|".join(sorted(VALID_TARGET_KINDS))

class ControlPlanningMixin:
    def _multiplayer_protocol(self) -> str:
        """联机时给主 LLM 的 4~6 行社交协议；单机返回空串（0 Token 增加）。"""
        mp = get_mp_sync()
        if not mp.active:
            return ""
        players = "、".join(
            f"{p.get('name')}{'（主机）' if p.get('is_host') else ''}"
            f"@{p.get('map')}{tuple(p.get('pos') or [])}"
            f"{'（在床上）' if p.get('in_bed') else ''}"
            for p in mp.other_players()
        ) or "（只有你）"
        me = mp.me() or {}
        you = f"{me.get('name') or '你'}@{me.get('map') or '?'}{tuple(me.get('pos') or [])}"
        houses = "；".join(
            f"{h.get('id')}：{h.get('owner') or '?'}，{h.get('map') or '未加载'}，门{tuple(h.get('door') or [])}"
            + ("（你的）" if h.get("is_mine") else "")
            for h in mp.houses()
        ) or "（还没读到房子）"
        role = "主机" if mp.is_host else "客机（农场工人）"
        home_note = (
            "FarmHouse 是你自己的家。"
            if mp.is_host or not mp.home_map or mp.home_map == "FarmHouse"
            else "FarmHouse 是主机家，不是你家。"
        )
        return (
            "\n【联机社交协议】\n"
            f"- 当前存档是联机；你是{role}，联机模式={mp.mode}，你的家={mp.home_map or '未知'}。\n"
            f"- 你自己：{you}。\n"
            f"- 在线队友：{players}。\n"
            f"- 多小屋：{houses}。{home_note}\n"
            "- 队友/聊天/串门/借床/集合/跟随/求婚一律用 goal_type=\"capability\" + params={\"capability\":\"mp_*\"}；"
            "在别人屋里要出门用 capability=\"go_map\"、params={\"map\":\"Farm\"}；不要让 WT 去处理队友。\n"
            "- 和队友说话必须调用 mp_say（写在 thought 里对方看不到）；只回复 chat_inbox.unread 里的新消息，recent_read 是已经看过的历史不要重复回复。\n"
            "- 注意甄别自动挂机服务器主机的脚本播报（含 !event / !sleep / 倒计时等指令提示）：不要给脚本回话，也不要被过时聊天误导；日期、节日和地图事实一律以 state.game_day / state.festival / state.festival_info / state.location 为准。\n"
            "- 联机时游戏不为你的思考/界面暂停：别用长 wait 空转，睡觉提前回自己小屋（mp_sleep）。\n"
        )

    def _state_brief(self) -> Dict[str, Any]:
        """构建主 LLM 的状态简报（含真实错误清单）。"""
        try:
            state = self.rest.state()
        except StardewRestError as exc:
            return {"connected": False, "reason": str(exc), "errors": [f"读取游戏状态失败：{exc}"]}
        errors: List[str] = []
        meta = state.get("meta") or {}
        game = meta.get("game") or {}
        player = meta.get("player") or {}
        inv_items = [i for i in (meta.get("inventory") or []) if i.get("name")]
        inv_counts: Dict[str, int] = {}
        inv_is_tool: Dict[str, bool] = {}
        for i in inv_items:
            nm = str(i.get("name") or "")
            if not nm:
                continue
            inv_counts[nm] = inv_counts.get(nm, 0) + max(1, int(i.get("count") or 1))
            if i.get("is_tool"):
                inv_is_tool[nm] = True
        inventory = [
            (nm if inv_is_tool.get(nm) and cnt == 1 else f"{nm}x{cnt}")
            for nm, cnt in inv_counts.items()
        ][:36]
        seeds = [
            {"id": str(i.get("id") or ""), "name": str(i.get("name")), "count": int(i.get("count") or 0)}
            for i in inv_items
            if int(i.get("category") or 0) == -74 or "种子" in str(i.get("name") or "")
        ][:12]
        farm_brief = dict(meta.get("farm") or {})
        if self.world is not None:
            try:
                catalog = self.world.crop_catalog()
                for s in seeds:
                    info = catalog.get(str(s.get("id") or ""))
                    if info:
                        s["seasons"] = info.get("seasons") or []
                        s["days"] = info.get("days")
                        s["regrow"] = info.get("regrow")
                        s["seed_price"] = info.get("seed_price")
                        s["sell_price"] = info.get("sell_price")
                farm_brief["plots"] = self.world.farm_plots("Farm")[:6]
            except Exception as exc:
                errors.append(f"farm_brief 读取失败：{type(exc).__name__}: {exc}")
        machines: List[Dict[str, Any]] = []
        action_tiles: List[Dict[str, Any]] = []
        furniture: List[Dict[str, Any]] = []
        try:
            from ..tasks.machine_task import MACHINE_NAMES

            cur_loc = str(player.get("location") or "")
            payload = (self.world.map_payload(cur_loc) if self.world is not None else {}) or {}
            for o in payload.get("objects") or []:
                if str(o.get("name") or "") in MACHINE_NAMES:
                    machines.append({"name": str(o.get("name")), "x": o.get("x"), "y": o.get("y")})
            seen_actions = set()
            for t in payload.get("tile_properties") or []:
                for key in ("Action", "TouchAction"):
                    val = str((t.get("props") or {}).get(key) or "").strip()
                    if not val or val in seen_actions:
                        continue
                    if val.startswith(("Message", "playSound", "NPCMessage")):
                        continue
                    seen_actions.add(val)
                    action_tiles.append({"x": t.get("x"), "y": t.get("y"),
                                         "action": val[:80], "key": key})
                if len(action_tiles) >= 64:
                    break
            hot = ("Buy", "Shop", "Mailbox", "TV", "Quest", "Garbage", "Door", "Warp",
                   "Minecart", "Sleep", "Arcade", "Jukebox", "Backpack")
            action_tiles.sort(key=lambda a: (0 if any(k in a["action"] for k in hot) else 1,
                                             str(a["action"])))
            action_tiles = action_tiles[:16]
            furniture: List[Dict[str, Any]] = []
            furniture_names = ("TV", "Bed", "Chest", "Fridge", "Kitchen", "Workbench", "Sewing", "Fireplace")
            for f in payload.get("furniture") or []:
                name = str(f.get("name") or "")
                if not any(k.lower() in name.lower() for k in furniture_names):
                    continue
                furniture.append({"name": name, "x": f.get("x"), "y": f.get("y")})
        except Exception as exc:
            errors.append(f"machines/action_tiles 读取失败：{type(exc).__name__}: {exc}")
        npcs = [
            {"name": n.get("name"), "map": n.get("location") or n.get("map"),
             "pos": [n.get("x"), n.get("y")]}
            for n in (meta.get("npcs") or [])[:8]
        ]
        pets = []
        for p in (meta.get("pets") or []):
            item: Dict[str, Any] = {
                "name": p.get("name"),
                "map": p.get("location") or p.get("map"),
                "pos": [p.get("x"), p.get("y")],
            }
            # 只在确实已摸过时标注，避免 "petted_today": false 给主 LLM 制造“每日打卡”暗示
            if p.get("petted_today"):
                item["petted_today"] = True
            pets.append(item)
        cur = str(player.get("location") or "")
        clock_int = int(game.get("time") or 600)
        tb = time_brief(clock_int)
        mine_match = MINE_INTERIOR_RE.search(cur)
        in_mine = bool(mine_match)
        mine_level = int(mine_match.group(1)) if mine_match else 0
        reach = {}
        if self.world is not None:
            try:
                reach = dict(list(self.world.reachable_maps(cur, 2).items())[:10])
            except Exception as exc:
                errors.append(f"reachable_maps 读取失败：{type(exc).__name__}: {exc}")
        menu = meta.get("menu") or {}
        mp = get_mp_sync()
        multiplayer_brief = None
        day_key = f"Y{game.get('year')}-{game.get('season')}-{int(game.get('day') or 0):02d}"
        if mp.active:
            multiplayer_brief = {
                "is_host": mp.is_host,
                "mode": mp.mode,
                "home_map": mp.home_map,
                "players": [
                    {"name": p.get("name"), "is_host": p.get("is_host"),
                     "map": p.get("map"), "pos": p.get("pos"), "in_bed": p.get("in_bed")}
                    for p in mp.other_players()
                ],
                "you": {
                    "name": (mp.me() or {}).get("name"),
                    "map": (mp.me() or {}).get("map"),
                    "pos": (mp.me() or {}).get("pos"),
                },
                "houses": [
                    {"id": h.get("id"), "owner": h.get("owner"), "map": h.get("map"),
                     "door": h.get("door"), "is_mine": h.get("is_mine")}
                    for h in mp.houses()
                ],
                "chat_inbox": mp.chat_for_brief(day_key, commit=False),
                "ready_check": mp.ready_check(),
            }
        memory_block: Dict[str, Any] = {}
        if self.memory is not None:
            for key, fn_name in (("today", "today_events"), ("summaries", "active_summaries")):
                fn = getattr(self.memory, fn_name, None)
                if callable(fn):
                    try:
                        memory_block[key] = fn(limit=12 if key == "today" else 6)
                    except Exception as exc:
                        errors.append(f"memory.{fn_name} 失败：{type(exc).__name__}: {exc}")
                        memory_block[key] = []
            recall_fn = getattr(self.memory, "recall", None)
            if callable(recall_fn):
                query = self.live_context.current_goal or self.live_context.current_activity
                if not query:
                    query = " ".join(self._recent_activities[-3:]) if getattr(self, "_recent_activities", None) else ""
                try:
                    memory_block["summaries"] = recall_fn(query, limit=6)
                except Exception as exc:
                    errors.append(f"memory.recall 失败：{type(exc).__name__}: {exc}")
        return {
            "game_day": f"Y{game.get('year')}-{game.get('season')}-{int(game.get('day') or 0):02d} "
                        f"{game.get('day_of_week') or ''}".strip(),
            "game_clock": tb["game_clock"],
            "real_time_note": tb["real_time_note"],
            "minutes_left_today": tb["minutes_left_today"],
            "clock": clock_int,
            "weather": "rain" if game.get("raining") else ("snow" if game.get("snowing") else "sun"),
            "festival": game.get("festival"),
            "festival_info": game.get("festival_info"),
            "location": cur,
            "in_mine": in_mine,
            "mine_level": mine_level,
            "pos": [player.get("tile_x"), player.get("tile_y")],
            "energy": player.get("energy"),
            "health": player.get("health"),
            "money": player.get("money"),
            "passed_out": bool(player.get("passed_out")),
            "knocked_out_notice": str(getattr(self, "_knocked_out_notice", "") or ""),
            "survival_notice": str(getattr(self, "_survival_notice", "") or ""),
            "inventory_slots": int(player.get("inventory_slots") or 12),
            "used_slots": int(player.get("used_slots") or 0),
            "inventory": inventory,
            "seeds": seeds,
            "free_slots": max(0, int(player.get("inventory_slots") or 12) - int(player.get("used_slots") or 0)),
            "has_rod": player.get("has_rod"),
            "nearby_npcs": npcs,
            "pets": pets,
            "multiplayer": multiplayer_brief,
            "reachable_maps": reach,
            "farm": farm_brief,
            "chests": list(meta.get("chests") or [])[:8],
            "machines": machines[:12],
            "action_tiles": action_tiles,
            "furniture": furniture[:12],
            "notes": str(getattr(self.memory, "notes", "") if self.memory is not None else ""),
            "last_night_report": (
                (getattr(self.memory, "night_reports", [])[-1].get("text") or "")[:1200]
                if self.memory is not None and getattr(self.memory, "night_reports", []) else ""
            ),
            "capabilities": self._build_capabilities(inv_items, player, machines, action_tiles,
                                                     bool(game.get("festival")), furniture,
                                                     bool(player.get("event_up"))),
            "active_ui": str(menu.get("type") or ""),
            "ui_seq": int(menu.get("menu_seq") or 0),
            "ui_text": str(menu.get("text") or "")[:8000],
            "ui_options": list(menu.get("options") or [])[:32],
            "ui_is_question": bool(menu.get("is_question")),
            "ui_elements": [
                {"index": i, "label": str(e.get("label") or e.get("name") or "")[:60]}
                for i, e in enumerate((menu.get("elements") or [])[:12])
            ],
            "last_dialogue": str(getattr(self, "_last_dialogue", ""))[:8000],
            "dialogue_transcript": list(getattr(self, "_dialogue_transcript", [])[-80:]),
            "last_ui": getattr(self, "_last_ui", {}) or {},
            "memory": memory_block,
            "plan_progress": [s.intent_text for s in self.macro_queue[:4]],
            "active_step": self.active_step.intent_text if self.active_step else "",
            "interrupted_task": self.interrupted_task,
            "task": self._task_brief(),
            "recent_moments": (self.moments.recent_moments(4) if getattr(self, "moments", None) is not None else []),
            "last_error": str(getattr(self, "last_error", "") or ""),
            "errors": errors,
        }

    def _build_capabilities(self, inventory, player, machines, action_tiles=None, festival=False,
                            furniture=None, event_up=False):
        """生成高层能力表。"""
        return build_capabilities(inventory, player, machines, action_tiles, festival, furniture, event_up)

    def _budget_ready_to_sleep(self, meta: Optional[Dict[str, Any]] = None) -> bool:
        """联机预算耗尽后是否应立刻上床：单机/无队友/有队友已上床/到晚间 22:00。"""
        if not self.mp.active:
            return True
        others = self.mp.other_players()
        if not others:
            return True
        if any(p.get("in_bed") for p in others):
            return True
        clock = 0
        if isinstance(meta, dict):
            try:
                clock = int((meta.get("game") or {}).get("time") or 0)
            except (TypeError, ValueError):
                clock = 0
        if not clock:
            try:
                clock = int(((self.rest.state().get("meta") or {}).get("game") or {}).get("time") or 0)
            except (StardewRestError, TypeError, ValueError):
                clock = 0
        return clock >= 2200

    def _sleep_on_budget(self, meta: Optional[Dict[str, Any]] = None) -> None:
        """预算耗尽不空等：先回家；联机白天队友还在干活则在屋里轻待命（不阻塞聊天），
        一旦有队友上床、队友下线或到 22:00 就立刻本地上床跨天恢复额度。"""
        now = time.time()
        if now - float(getattr(self, "_budget_sleep_ts", 0.0) or 0.0) < 300.0:
            self._idle_until = now + 60.0
            return
        self._budget_sleep_ts = now
        self.last_error = ""
        self.live_context.current_activity = "今天的主 LLM 额度用完了，先回家休息"
        home = self.mp_home()

        def _state_meta() -> Dict[str, Any]:
            try:
                return dict(self.rest.state().get("meta") or {})
            except StardewRestError:
                return {}

        started = time.time()
        cur_meta = dict(meta) if isinstance(meta, dict) and meta else _state_meta()
        loc = str(((cur_meta.get("player") or {}).get("location")) or "")
        if not loc or loc != home:
            if self.executor is None:
                self.last_error = "预算耗尽自动睡觉失败：executor 未装配，无法回家"
                self._idle_until = time.time() + 300.0
                self._log_runtime("budget_sleep", ok=False, elapsed=0.0,
                                  error=self.last_error[:240])
                return
            travel = ExecResult(mode="budget_go_home")
            if not self.executor._travel(home, travel, self._set_progress, exact_map=True):
                self.last_error = f"预算耗尽回家失败：{travel.message[:160]}"
                self._idle_until = time.time() + 300.0
                self._log_runtime("budget_sleep", ok=False, elapsed=round(time.time() - started, 3),
                                  error=self.last_error[:240])
                return
            cur_meta = _state_meta()
            if cur_meta:
                self.mp.update(cur_meta)
            loc = str(((cur_meta.get("player") or {}).get("location")) or "")
            if loc != home:
                self.last_error = f"预算耗尽回家失败：仍在 {loc or '未知地图'}"
                self._idle_until = time.time() + 300.0
                self._log_runtime("budget_sleep", ok=False, elapsed=round(time.time() - started, 3),
                                  error=self.last_error[:240])
                return

        # 联机白天队友都在干活：留在屋里轻量待命（不阻塞 420s、不刷日志），
        # 队友上床或 22:00 后由 tick() 秒级触发上床，期间聊天快回与用户建议照常响应。
        if not self._budget_ready_to_sleep(cur_meta):
            self._budget_waiting_bed = True
            self._budget_sleep_ts = 0.0
            self._idle_until = 0.0
            self.live_context.current_activity = "今日额度已用完，已回屋休息，等队友准备睡觉"
            clock = int((cur_meta.get("game") or {}).get("time") or 0)
            self._log_runtime("budget_sleep", ok=True, waiting=True,
                              elapsed=round(time.time() - started, 3),
                              reason="teammates_working_daytime", clock=clock, location=loc)
            return

        self._budget_waiting_bed = False
        self.live_context.current_activity = "今天的主 LLM 额度用完了，先睡觉，明天再继续"
        args = {"house": home} if self.mp.active else {}
        timeout = 420.0 if self.mp.active else 300.0
        try:
            ack = self.rest.command("sleep", args, timeout=timeout)
        except StardewRestError as exc:
            self.last_error = f"预算耗尽自动睡觉失败：{type(exc).__name__}: {exc}"
            self._idle_until = time.time() + 300.0
            self._log_runtime("budget_sleep", ok=False, elapsed=round(time.time() - started, 3),
                              error=self.last_error[:240])
            return
        ok = bool(ack.get("ok"))
        if ok:
            self._idle_until = time.time() + 30.0
        else:
            self.last_error = f"预算耗尽自动睡觉未被游戏接受：{str(ack.get('result') or '')[:200]}"
            self._idle_until = time.time() + 300.0
        self._log_runtime("budget_sleep", ok=ok, elapsed=round(time.time() - started, 3),
                          message=str(ack.get("result") or "")[:240])

    def _request_macro_plan(self, user_intent: Optional[str] = None, reason: str = "") -> None:
        """请求主 LLM 宏计划并严格解析。"""
        started = time.time()
        self._plan_started_ts = started

        def _log(outcome: str, **extra: Any) -> None:
            self._log_runtime("plan", elapsed=round(time.time() - started, 3),
                              outcome=outcome, user_intent=bool(user_intent), **extra)

        if not user_intent and self._sticky_user_goal and time.time() - self._sticky_user_ts < 300:
            user_intent = self._sticky_user_goal
        brief = self._state_brief()
        # 统一用规范化的 day_stamp（不含星期），避免与快照路径格式不一致导致账本反复清零
        self.ledger.start_day(str(getattr(self.live_context, "day_stamp", "") or brief.get("game_day") or ""))
        can_plan = self._can_ui_llm() if user_intent else self._can_main_llm()
        if not can_plan:
            self.live_context.current_activity = "主 LLM 预算耗尽，先睡觉到明天"
            self._cancel_task()
            self.macro = None
            self.macro_queue.clear()
            self.active_step = None
            self.last_error = ""
            # 预算耗尽后不要每个 tick 都重试；有 LLM 时直接本地睡觉跨天，不空等。
            self._idle_until = time.time() + 60.0
            _log("budget_exhausted", calls_today=self.ledger.calls_today)
            if self.llm_chat_fn is not None:
                self._sleep_on_budget()
            return
        system = (
            "你是星露谷数字人「星露谷中的自己」的决策者。只输出一个 JSON 对象：\n"
            '{"mode":"macro_plan|wait","thought":"一句心里话","mood":"2-4字",'
            '"plan_steps":[{"step_id":"s1","intent_text":"要做什么","goal_type":'
            '"location_activity|entity_interaction|area_exploration|return_and_rest|capability",'
            '"target_hint":{"kind":"' + TARGET_KIND_ENUM + '",'
            '"name":null,"location_hint":"unknown"},"priority":1,"stop_condition":"action_completed","params":null}],'
            '"notes":null}\n'
            "分工：你只决定做什么、做到什么程度；不选工具、不写网格坐标、不手动规划换图步骤。目的地、商店柜台与动作由本地 WT 自动跨图解析。\n"
            "target_hint.kind 必须按意图精确填写，它决定动作族：\n"
            "  砍树/采木=tree，敲石头=rock，清理杂草树枝=debris，纯逛逛=exploration，采野果=forage，\n"
            "  钓鱼=water_shore，给水壶灌水=water_source，种地/浇水/收获=crop，摸宠物=pet/animal，\n"
            "  找 NPC 说话=npc，下矿=mine，卖货出货=shipping_bin，存箱子/整理背包=chest，\n"
            "  收机器/用机器=machine，看电视=tv，去商店买东西或升级背包=shop，参加节日=festival，回家睡觉=home。\n"
            "严禁把砍树写成 exploration，严禁把灌水写成 water_shore（那是钓鱼）。\n"
            "商店与升级背包：直接用 goal_type=\"location_activity\"、target_hint.kind=\"shop\"（如“去皮埃尔店买防风草种子”、“去升级背包”、“去鱼店买鱼饵”），"
            "WT 会自动选对商店与柜台打开菜单，随后由你在界面里看价格决策，不需填地图名；多数商店 09:00 才开门，未到营业时间不必把 shop 排进队列。\n"
            "决策顺序：1) 有 user_intent（玩家实时提醒/建议）时必须优先按它调整，严格遵守其中的停止/改向要求（如“别挖矿”“别买种子”“去出货”），缺前提最多补 1 步前置；2) 没有就自己决定此刻最值得做的一件事；"
            "3) 确实无事才 wait。\n"
            "从 state 里真实存在的人/宠物/地点/物品自己决定；不要按固定的活动顺序，也不要默认某一种活动。\n"
            "摸宠物只是顺路可选的轻松互动，不是每天开局的必做任务；标注 petted_today=true 说明今天已摸过无需重复，雨天宠物多在室内不必专门去找。\n"
            "recent_activities 里如果同一类活动已经连续多次，考虑换一件不同的事；只是提示，不强制。\n"
            "state.passed_out / knocked_out_notice / survival_notice 非空时，说明上一天被打晕、晕倒或保命跑回家；"
            "系统只给事实，感受和记忆由你自己写进 notes/日记；先确认钱/背包损失，不要当成正常睡醒。\n"
            "state.errors 非空表示上一轮出现真实错误（WT 拒收/执行失败/LLM 失败），必须针对它调整计划，"
            "不要假装没发生。\n"
            "专项服务（仅在常规 WT 动作不覆盖且你主动决定时使用）：goal_type=\"capability\"，params={\"capability\":...}：\n"
            "  制作/料理/进食/存取箱：craft(recipe,count?)、cook(recipe,count?)、eat(item)、take_items(items?)、store_items(items?)、tidy_backpack；"
            "state.chests 显示农场/小屋各箱子已存物品，存进去的东西随时可用 take_items(items=物品名或列表，留空/\"all\"取全部) 自动跨图取出。\n"
            "  建设/养殖/升级：build(building)、upgrade_house、upgrade_tool(tool?)、buy_animal(animal)、care_animals(仅鸡舍/畜棚动物，不含猫狗宠物)、place_item(item)；\n"
            "  社交/收集/城镇：give_gift(npc,item)、gift_info(npc)、donate_museum、donate_bundles(check_only?)、crack_geodes(item?)、quest_board(accept?)、check_crab_pots；\n"
            "  出货/节日/设施：ship_items(items=[物品名,...])、ship_all、festival_action(action=enter|greet|start|leave|grange)、facility_batch(action)。\n"
            "  战斗：fight(radius?,max_seconds?)；矿洞里没在挖矿任务时被怪贴脸会先自动自卫，你也可以主动调它清怪。\n"
            "  矿洞出洞：leave_mine。只在 location 为 UndergroundMine* / MineShaft* 地下矿层时使用；Mine 是地面矿洞入口大厅，离开 Mine 直接用 capability=\"go_map\"（如 map=\"Farm\"）或正常规划别的地点。\n"
            "  节日：普通节日（入场/打招呼/开始主活动/离场/展览柜）一律用 goal_type=\"capability\"、params={\"capability\":\"festival_action\",\"action\":\"enter|greet|start|leave|grange\"}，不要用 target_hint.kind=\"festival\" 走 WT；"
            "是否有节日以 state.festival_info 为准，联机客机入场后可先 greet 打招呼再 start；冬日夜市（冬 15–17 日 17:00 后）是可选的，"
            "不是必须去。想去就 capability=\"go_map\"、params={\"map\":\"Beach\"}；已经在夜市时摊位用 "
            "area_exploration 逛，不要用 shop/festival 目标；不想逛就 go_map 离开或回农场，不要反复试同一个目标。\n"
            "出货与存箱分工：星露谷赚钱主要靠把收获的作物、采集物、鱼和多余矿产放进出货箱（ship_items）；箱子主要用于存放建材、种子、备用物品。"
            "资金紧张或箱子囤满可售物品时，可先从 state.chests 用 take_items 取出再 ship_items 变现，不要刚取出来又存回箱子；传物品名只写纯名称（不带 x数量）。"
            "ship_items(items=[...]) 只出货列出物品；ship_all 会出货背包全部非工具（含种子/食物），想保留种子/食物时请用 ship_items。\n"
            "农田状态：state.farm.thirsty 表示需要浇水的作物数，state.farm.ready 表示可收获数；是否浇水、什么时候浇由你结合天气与体力自行决定。\n"
            "睡觉规则：未到 20:00 且体力 > 40 时不要规划 home/sleep 步骤，除非用户明确要求。\n"
            "价格/材料没有现成数据时自己估、自己记在 notes；猜错就按游戏失败结果自己承担、自己改。\n"
            "时间：state.game_clock 是游戏刻 HH:MM；现实换算见 real_time_note。要限时就把 stop_condition 写成 "
            "'by 17:00'（游戏刻），本地会做可行性检查。\n"
            "params 只在需要时写：\n"
            "- 矿洞：{\"mine\":{\"game_hours\":3,\"target_floor\":10,\"target_ores\":10}}；"
            "挖到点/受阻后再让你审查是否继续。\n"
            "- 农田：{\"farm\":{\"plot_id\":\"P3\",\"width\":5,\"height\":6,\"seed\":\"防风草种子\","
            "\"ops\":[\"clear\",\"till\",\"plant\",\"water\"]}}；地块从 state.farm.plots 选，ops 可自由组合 clear/till/plant/water/harvest，宽高按种子数决定，别把田开小。\n"
            "- 机器：{\"machine\":{}} 收产物；{\"machine\":{\"item\":\"铜矿石\"}} 给空机器放料。"
            "按 state.machines 的数量决定值不值得去。\n"
            "notes：你自己记的短记（价格猜测、升级结论等），可错；按之后的对话框/失败结果自己改，≤200字。\n"
            "界面：所有弹窗/对话/剧情由独立 UI 层自动处理，宏规划的 capability 里不存在 dialogue / skip_event / close_menu。"
            "state.active_ui 为空时说明当前没有打开界面，last_dialogue/dialogue_transcript/last_ui 只是已看过的历史记录，不要规划去关闭或推进它们。\n"
            "硬约束：不写坐标；location_hint=unknown 可以；只能写 state 里真实存在的地名/人名/动物名；"
            "thought≤40字、mood≤4字、plan_steps≤3（最多5），intent_text≤20字；不要解释 JSON。"
        )
        # 单机时 0 Token 增加：只有 meta.multiplayer 非空才追加联机协议
        protocol = self._multiplayer_protocol()
        if protocol:
            system = system + protocol
        loop_guard = str(getattr(self, "_loop_guard_notice", "") or "")
        user = {
            "state": brief,
            "notes": str(getattr(self.memory, "notes", "") if self.memory is not None else ""),
            "user_intent": user_intent or "",
            "interrupt_reason": reason,
            "recent_results": [r for r in [self.last_result.to_dict() if self.last_result else None] if r],
            "recent_activities": list(getattr(self, "_recent_activities", []))[-8:],
        }
        if loop_guard:
            user["loop_guard"] = loop_guard
        messages = [{"role": "system", "content": system},
                    {"role": "user", "content": json.dumps(user, ensure_ascii=False)}]
        approx_prompt = (len(str(system)) + len(json.dumps(user, ensure_ascii=False))) // 2
        try:
            raw = self._call_main_llm(messages)
        except Exception as exc:
            self.last_error = f"主 LLM 调用失败：{type(exc).__name__}: {exc}"
            self.live_context.current_activity = "主 LLM 调用失败，保留现场，不本地兜底"
            self._idle_until = time.time() + 15.0
            self.ledger.record_main_llm(approx_prompt, 0)
            self.active_step = None
            # 重规划失败必须清空残余队列：避免前置失败后因 LLM 超时继续跳步执行依赖前置的后续动作
            self.macro_queue.clear()
            _log("llm_error", error=f"{type(exc).__name__}: {exc}"[:240])
            return
        self.ledger.record_main_llm(approx_prompt, len(str(raw)) // 2)
        resp, errors = parse_strict_macro_response(str(raw), audit=self.audit, context_tag="macro_plan")
        if resp is None:
            fix_msgs = messages + [
                {"role": "assistant", "content": str(raw)[:1200]},
                {"role": "user", "content": "上面这份 JSON 不合规："
                                            + "；".join(str(e) for e in errors[:4])
                                            + "。请严格按 schema 重新输出完整 JSON（不要解释）。"},
            ]
            try:
                raw2 = self._call_main_llm(fix_msgs)
            except Exception as exc:
                self.last_error = f"主 LLM 重写调用失败：{type(exc).__name__}: {exc}"
                self.live_context.current_activity = "主 LLM 重写失败，保留现场"
                self._idle_until = time.time() + 60.0
                self.active_step = None
                self.macro_queue.clear()
                _log("llm_retry_error", error=f"{type(exc).__name__}: {exc}"[:240])
                return
            self.ledger.record_main_llm(approx_prompt, len(str(raw2)) // 2)
            resp2, errors2 = parse_strict_macro_response(str(raw2), audit=self.audit,
                                                         context_tag="macro_plan_retry")
            if resp2 is not None:
                self._commit_brief_chat(brief)
                self._apply_macro(resp2)
                return
            errors = errors2 or errors
        if resp is None:
            self.last_error = f"主 LLM 输出不合规：{errors[:2]}"
            self.live_context.current_activity = "主 LLM 输出不合规，保留现场，不本地兜底"
            self.active_step = None
            self.macro_queue.clear()
            _log("parse_error", errors=[str(e) for e in errors[:3]])
            return
        self._commit_brief_chat(brief)
        self._apply_macro(resp)

    def _commit_brief_chat(self, brief: Dict[str, Any]) -> None:
        """仅在主 LLM 真正成功产出计划后提交本次未读聊天为已读，避免预算耗尽/超时吞消息。"""
        mp_brief = (brief or {}).get("multiplayer") if isinstance(brief, dict) else None
        if not isinstance(mp_brief, dict):
            return
        unread = list(((mp_brief.get("chat_inbox") or {}).get("unread")) or [])
        if not unread:
            return
        day_key = str(getattr(self.live_context, "day_stamp", "") or brief.get("game_day") or "").split(" ")[0]
        try:
            get_mp_sync().commit_brief_chat(unread, day_stamp=day_key)
        except Exception:  # noqa: BLE001
            pass

    def _call_main_llm(self, messages: List[Dict[str, str]]) -> str:
        """唯一主 LLM 出口：45s 硬超时 + 空 content 显式报错（禁止静默重试掩盖）。"""
        if self.llm_chat_fn is None:
            raise RuntimeError("主 LLM 未装配")
        pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
        try:
            future = pool.submit(self.llm_chat_fn, messages)
            try:
                raw = future.result(timeout=MAIN_LLM_TIMEOUT_SEC)
            except concurrent.futures.TimeoutError as exc:
                raise TimeoutError(f"主 LLM 调用超过 {MAIN_LLM_TIMEOUT_SEC:.0f}s 硬超时") from exc
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
        text = str(raw or "")
        if not text.strip():
            raise RuntimeError("主 LLM 返回空 content（疑似 reasoning 耗尽）")
        return text

    def _apply_macro(self, resp: MacroPlanResponse) -> None:
        """应用合法宏计划到队列与记忆。"""
        hist = list(getattr(self, "_recent_activities", []))
        for st in (resp.plan_steps or []):
            hist.append(f"{(st.target_hint.kind if st.target_hint else '')}:{st.intent_text}"[:80])
        self._recent_activities = hist[-20:]
        self.macro = resp
        self.plan_epoch += 1
        self.macro_queue = [s for s in resp.plan_steps if s.status == "pending"]
        self.active_step = None
        self._last_task_brief = {}
        self._window_miss_count = 0
        if getattr(resp, "notes", None) and self.memory is not None:
            self.memory.set_note(str(resp.notes))
        self.live_context.current_thought = resp.thought
        self.live_context.current_mood = resp.mood
        if resp.mode == "wait" or not self.macro_queue:
            self.live_context.current_activity = "暂时没有新计划，先发会儿呆"
        tries = getattr(self, "_travel_tries", None)
        if isinstance(tries, dict):
            tries.clear()
        # 上一次执行错误已经喂给这轮 LLM 了，不能永久粘在 state.last_error 里：
        # 否则“喷壶”这种一次性误报会污染之后每一轮计划和聊天。
        self.last_error = ""
        started = float(getattr(self, "_plan_started_ts", 0.0) or 0.0)
        step_detail = [
            {"kind": str(getattr(s.target_hint, "kind", "") or ""),
             "hint": str(getattr(s.target_hint, "location_hint", "") or ""),
             "name": str(getattr(s.target_hint, "name", "") or ""),
             "intent": str(s.intent_text or "")[:40]}
            for s in (resp.plan_steps or [])[:5]
        ]
        self._log_runtime("plan", elapsed=round(time.time() - started, 3) if started else 0.0,
                          outcome="ok", mode=str(resp.mode or ""),
                          steps=len(resp.plan_steps or []), queue=len(self.macro_queue),
                          thought=str(resp.thought or "")[:120], plan_steps=step_detail)

    def _replan(self, reason: str = "", user_intent: Optional[str] = None) -> None:
        """清空当前计划并重新请求。"""
        self._cancel_task()
        self.plan_epoch += 1
        self.macro = None
        self.macro_queue.clear()
        self.active_step = None
        self._request_macro_plan(user_intent=user_intent, reason=reason)

    def _step_window_ok(self, step: MacroPlanStep) -> bool:
        """只拦“时间窗已经过了”的任务；本地不做耗时估算的硬承诺，避免死循环。"""
        win = parse_window(step.stop_condition)
        if not win:
            return True
        if str(getattr(step, "goal_type", "")) == "return_and_rest":
            return True
        now = self._current_clock_int()
        left = clock_minutes(win[1]) - clock_minutes(now)
        if left < 10:
            self._window_miss_count = getattr(self, "_window_miss_count", 0) + 1
            self._set_progress(
                f"时间窗只剩 {max(0, left)} 游戏分钟（现在 {now // 100:02d}:{now % 100:02d}，截止 "
                f"{win[1] // 100:02d}:{win[1] % 100:02d}），赶不上就不开始"
            )
            if self._window_miss_count >= 2:
                self._idle_until = time.time() + 120.0
            return False
        return True

    def _describe_grounding(self, wt_out: Any) -> str:
        """把 WT 四态结果翻译成一句活动描述。"""
        mode = str(wt_out.destination_resolution_mode)
        dest = wt_out.destination.map_name
        prim = wt_out.arrival_action.primitive_cmd
        return {
            "exact_local_entity": f"就在{self.live_context.location}，去{dest}做{prim}",
            "cross_map_known_entity": f"去{dest}做{prim}",
            "search_candidates_unknown_location": f"不确定在哪，先去{dest}找找",
            "escalate_to_main_llm": "这事得我自己想想怎么弄",
        }.get(mode, f"{mode} -> {dest} {prim}")

    def _escalate(self, result: ExecResult) -> None:
        """把失败交回主 LLM 重规划。"""
        reason_text = str(result.escalation_reason or result.message or "").strip()
        now = time.time()
        kind = str(getattr(self, "_current_step_kind", "") or "")
        # 小模型同一个失败会换措辞（喷壶/鱼竿/斧/refill_can/fish…）。若按完整 reason 做 key，
        # 每次换词都会重置 streak，形成 1~2 秒一次的重规划死循环；按“模式+kind”归并冷却。
        # 编造不存在的 capability（如 dialogue/skip_event）按全局统一归并，避免交替换名字绕过冷却。
        if "未知/已删除的 capability" in reason_text or "未知的联机能力" in reason_text:
            key = "unknown_capability"
        else:
            key = f"{result.mode}:{kind or self._current_step_intent or reason_text}"[:200]
        detail = f"{result.mode}:{reason_text}"[:200]
        self.live_context.current_activity = f"需要主 LLM 接管：{reason_text}"
        self.last_error = f"执行受阻：{detail}"[:500]
        if self.llm_chat_fn is None:
            self.active_step = None
            self.macro_queue.clear()
            self._escalate_until = now + 30.0
            self._last_escalation = key
            self._log_runtime("escalate", outcome="no_llm", key=key, hint_kind=kind,
                              reason=reason_text[:300])
            if self.memory is not None:
                try:
                    self.memory.add_short_term(f"执行受阻：{detail}"[:200], source="stardew_v2")
                except Exception:
                    pass
            return
        if key == self._last_escalation and now < self._escalate_until:
            self.active_step = None
            # 冷却命中必须清空队列：否则会跳过失败的前置步骤（如先出货/砍树），
            # 下一拍直接执行后面的 sleep/买东西，造成“跳步误执行”。
            self.macro_queue.clear()
            self._idle_until = max(
                float(getattr(self, "_idle_until", 0.0) or 0.0),
                self._escalate_until,
            )
            self._log_runtime("escalate", outcome="cooldown", key=key, hint_kind=kind,
                              idle_until=round(self._escalate_until, 3), reason=reason_text[:300])
            return
        streaks = getattr(self, "_fail_streaks", None)
        if not isinstance(streaks, dict):
            streaks = self._fail_streaks = {}
        short_key = key[:80]
        streak = int(streaks.get(short_key, 0)) + 1
        streaks[short_key] = streak
        self._last_escalation = key
        cooldown = 5.0 if streak == 1 else (12.0 if streak == 2 else 25.0)
        self._escalate_until = now + cooldown
        self._log_runtime("escalate", outcome="replan", key=key, hint_kind=kind, streak=streak,
                          cooldown=cooldown, reason=reason_text[:300])
        bans = getattr(self, "_kind_fail_until", None)
        if not isinstance(bans, dict):
            bans = self._kind_fail_until = {}
        if kind and streak >= 2 and key != "unknown_capability":
            # 同类目标连续失败：给主 LLM 一个短期禁用提示，别一直重发同一种 target_hint.kind。
            bans[kind] = now + max(cooldown, 30.0)
        for k, until in list(bans.items()):
            if float(until or 0.0) <= now:
                bans.pop(k, None)
        banned = [k for k, until in bans.items() if float(until or 0.0) > now]
        if streak >= 2:
            if key == "unknown_capability":
                self._loop_guard_notice = (
                    f"警告：已连续 {streak} 次调用不存在的 capability。"
                    "严禁编造提示词列表之外的 capability（如 dialogue/skip_event/close_menu）；"
                    "弹窗/对话由独立 UI 层自动处理，请改用合法的常规目标或提示词里明确列出的 capability。"
                )
            else:
                extra = (f"；近期不要再用 target_hint.kind={'、'.join(banned)}" if banned else "")
                self._loop_guard_notice = (
                    f"警告：同类受阻已连续发生 {streak} 次（{short_key}）。严禁重复相同步骤{extra}，"
                    "请改用 capability（如 ship_items/ship_all/go_shop）或切换其他行动目标。"
                )
        else:
            self._loop_guard_notice = ""
        if streak >= 4:
            self._sticky_user_goal = ""
            self._sticky_user_ts = 0.0
        if self.memory is not None:
            try:
                self.memory.add_short_term(f"执行受阻：{detail}"[:200], source="stardew_v2")
            except Exception:
                pass
        detail_msg = str(getattr(result, "message", "") or "").strip()
        reason = f"escalate:{detail}" + (f"；具体失败：{detail_msg[:160]}" if detail_msg else "")
        self._request_macro_plan(user_intent=self._sticky_user_goal or self._current_step_intent or None, reason=reason)
