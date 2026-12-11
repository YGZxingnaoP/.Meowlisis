# -*- coding: utf-8 -*-
"""回归测试：战斗贴近/矿洞自卫/停止信号/越界容错/商店前缀归一化/关门预检。

不依赖游戏实例：全部用假 executor/rest/world 验证控制层与接地层的纯逻辑。
"""
from __future__ import annotations

import sys
import time
from pathlib import Path
from types import SimpleNamespace

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

PLUGIN = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN))

from agent.control.controller import StardewAgentController  # noqa: E402
from agent.execution.exec_base import ExecutorBaseMixin  # noqa: E402
from agent.execution.exec_primitives import ExecutorPrimitivesMixin  # noqa: E402
from agent.execution.services import run_service  # noqa: E402
from agent.grounding.wt_service import WTError, WorldTranslatorV3Service  # noqa: E402
from agent.schemas_v2 import (  # noqa: E402
    ArrivalActionSpec,
    DestinationSpec,
    MacroPlanStep,
    TargetHint,
    WTOutputV2,
)
from agent.social.mp_sync import MultiplayerSync  # noqa: E402
from agent.tasks.mine_combat import MineCombatMixin  # noqa: E402
from agent.tasks.mine_task import MineTask  # noqa: E402
from agent.world_data import WorldData  # noqa: E402

META_MINE = {
    "game": {"year": 1, "season": "winter", "day": 15, "time": 1745},
    "player": {"location": "UndergroundMine2", "tile_x": 5, "tile_y": 5,
               "health": 60, "max_health": 100, "energy": 150, "inventory_slots": 36, "used_slots": 2},
    "inventory": [{"name": "木材", "count": 3, "category": -16}],
    "npcs": [{"name": "Green Slime", "monster": True, "threat": True, "x": 7, "y": 5}],
}


class _Exec:
    def __init__(self, responses=None):
        self.responses = list(responses or [])
        self.cmds = []

    def _command(self, tool, args, timeout=180.0):
        self.cmds.append((tool, dict(args), timeout))
        if self.responses:
            return {"ok": True, "result": self.responses.pop(0)}
        return {"ok": True, "result": "成功：ok"}


class _Rest:
    def __init__(self, meta):
        self.meta = meta
        self.cmds = []

    def state(self):
        return {"ok": True, "meta": self.meta}

    def command(self, tool, args=None, timeout=None, raise_on_error=False):
        self.cmds.append((tool, dict(args or {}), timeout))
        return {"ok": True, "result": "成功：ok"}

    def get(self, path, timeout=None, raise_on_error=True):
        return {"ok": True}

    def location(self, name, passability=True):
        return {}

    def clear_location_cache(self):
        pass


class _Combat(MineCombatMixin):
    def __init__(self, responses):
        self.executor = _Exec(responses)
        self.kills = 0
        self._combat_ignore = {}
        self._combat_stall = 0
        self.progress = lambda _s: None

    def _meta(self):
        return META_MINE

    def _pos(self, meta=None):
        return (5, 5)

    def _say(self, text):
        pass


class _FarmPrim(ExecutorPrimitivesMixin):
    def __init__(self):
        self.cmds = []

    def _meta(self):
        return {"farm": {}, "inventory": [], "player": {"tile_x": 10, "tile_y": 20}}

    def _pos(self, meta):
        return (10, 20)

    def _command(self, tool, args, timeout=900.0):
        self.cmds.append((tool, dict(args)))
        return {"ok": True, "result": "成功：ok"}

    def _pickup_debris(self, radius=8, progress=None):
        return 0

    def _complex_menu(self, meta):
        return None


class _ShopWorld:
    def __init__(self, hours):
        self.hours = hours

    def shop_hours(self, _name):
        return self.hours


class _ShopExec(ExecutorBaseMixin):
    def __init__(self, hours, now):
        super().__init__(_Rest({"game": {"time": now}}), _ShopWorld(hours))


def main() -> int:
    results = []

    def check(label, ok, detail=""):
        results.append(ok)
        print(f"[{'PASS' if ok else 'FAIL'}] {label}{(' — ' + detail) if detail else ''}")

    # 1) fight 0 挥剑 -> 失败 + 忽略；正常击杀 -> kills 累加
    combat = _Combat(["挥了 0 下，打倒 0 只，吃了 0 次东西，生命 60/100，附近还剩 1 只",
                      "挥了 3 下，打倒 1 只，吃了 0 次东西，生命 60/100，附近还剩 0 只"])
    from agent.executor_v2 import ExecResult
    first = combat._fight_nearby(ExecResult(), 2, 12)
    ignored = dict(combat._combat_ignore)
    second = combat._fight_nearby(ExecResult(), 2, 12)
    check("fight 0 挥剑判失败并记忽略", (not first) and bool(ignored), f"ignored={list(ignored)}")
    check("fight 击杀累加到 kills", second and combat.kills == 1, f"kills={combat.kills}")
    check("fight 传 max_seconds=12 与 25s 超时",
          combat.executor.cmds[0][1].get("max_seconds") == 12 and combat.executor.cmds[0][2] == 25.0)

    # 2) MineTask 收到停止信号后不再执行任何动作
    stopped = MineTask(executor=_Exec(), world=None, rest=_Rest(META_MINE), should_stop=lambda: True)
    out = stopped.step()
    check("MineTask 停止信号立即中止", stopped.done and out.action == "stopped"
          and not stopped.executor.cmds, f"reason={out.message}")

    # 3) fight capability 注册
    fe = _Exec()
    res = run_service("fight", {"radius": 6, "max_seconds": 12}, fe, _Rest({}), None, None)
    check("capability=fight 路由到 fight 原语",
          res.ok and fe.cmds and fe.cmds[0][0] == "fight"
          and fe.cmds[0][1].get("max_seconds") == 12)

    # 4) clear_area 无坐标时按玩家位置补 ±4
    prim = _FarmPrim()
    wt = WTOutputV2(
        schema_version=3, map="Farm", destination_resolution_mode="exact_local_entity",
        semantic_intent={},
        destination=DestinationSpec(map_name="Farm", area_type="farm_courtyard", target_tile=None),
        move_strategy="none",
        arrival_action=ArrivalActionSpec(execution_owner="local_primitive",
                                         primitive_cmd="clear_area", primitive_args={}),
        relevant_objects=[], dynamic_entities_summary=[],
        environment_summary={"target_accessibility": "unknown"},
        needs_escalation={"required": False},
    )
    prim._run_primitive(wt, None, ExecResult(), None)
    args0 = prim.cmds[0][1] if prim.cmds else {}
    check("clear_area 无坐标补 ±4 区域",
          (args0.get("x1"), args0.get("y1"), args0.get("x2"), args0.get("y2")) == (6, 16, 14, 24),
          str(args0))

    # 5) shop/设施 target_entity_id 归一化
    norm = WorldTranslatorV3Service.normalize_entity_id
    check("商店 target_entity_id 归一化为 None", norm("shop", "shop_backpack:upgrade_backpack") is None)
    check("NPC/宠物实体 ID 保留", norm("npc", "npc:Penny") == "npc:Penny" and norm("pet", "pet:cat") == "pet:cat")

    # 6) 打烊预检（整点到关门时间也要算关门）
    closed_exec = _ShopExec((900, 1600), 1745)
    reason = closed_exec._shop_closed_reason("Blacksmith")
    boundary_exec = _ShopExec((900, 1600), 1600)
    open_exec = _ShopExec((900, 1600), 1200)
    check("打烊商店返回原因", "不营业" in reason, reason)
    check("关门整点算已打烊", "不营业" in boundary_exec._shop_closed_reason("Blacksmith"))
    check("营业时间内放行", open_exec._shop_closed_reason("Blacksmith") == "")

    # 7) 矿洞无回血食物 -> 撤退线 0.35；有怪贴近自动自卫
    rest = _Rest(META_MINE)
    ctl = StardewAgentController(rest=rest, world=None, wt_service=None, executor=None,
                                 memory=None, llm_chat_fn=None, config={})
    check("矿洞无食物撤退线 0.35", abs(ctl._health_ratio(META_MINE) - 0.35) < 1e-6,
          str(ctl._health_ratio(META_MINE)))
    out_def = ctl._auto_defense(META_MINE)
    check("矿洞有怪自动 fight", out_def is not None and rest.cmds
          and rest.cmds[0][0] == "fight", str(out_def))
    ctl._defense_ts = 0.0
    with_food = dict(META_MINE)
    with_food["inventory"] = [{"name": "奶酪", "count": 1, "edible": 50}]
    check("有食物时撤退线回到默认 0.25",
          abs(ctl._health_ratio(with_food) - ctl.p0_health_ratio) < 1e-6)

    # 8) 出矿意图路由：home 保留完整链路、已有 capability 不覆盖
    def mk_step(intent, kind, params=None):
        return MacroPlanStep(
            step_id="s1", intent_text=intent, goal_type="location_activity",
            target_hint=TargetHint(kind=kind, location_hint="unknown"),
            priority=1, stop_condition="action_completed", params=params or {},
        )

    route_ctl = StardewAgentController(rest=_Rest(META_MINE), world=None, wt_service=None, executor=None,
                                      memory=None, llm_chat_fn=None, config={})
    route_ctl.live_context.location = "UndergroundMine2"
    home_step = mk_step("回家睡觉", "home")
    route_ctl._start_task(home_step)
    check("kind=home 不被截成 leave_mine",
          not str((home_step.params or {}).get("capability") or ""))
    explore_step = mk_step("离开矿洞回地面", "exploration")
    route_ctl._start_task(explore_step)
    check("矿洞内出矿意图改派 leave_mine",
          str((explore_step.params or {}).get("capability")) == "leave_mine")
    capped = mk_step("离开矿洞", "mine", {"capability": "go_map", "map": "Farm"})
    route_ctl._start_task(capped)
    check("已有 capability 不被覆盖",
          str((capped.params or {}).get("capability")) == "go_map")

    # 10) 矿洞内 tick 压缩：MineTask 0.08s，刚受击 0.02s
    route_ctl.task = object()
    route_ctl.live_context.location = "UndergroundMine2"
    route_ctl._damage_ts = 0.0
    check("矿洞 MineTask tick=0.08", abs(route_ctl._tick_interval() - 0.08) < 1e-9,
          str(route_ctl._tick_interval()))
    route_ctl._damage_ts = time.time()
    check("刚受击 tick=0.02", abs(route_ctl._tick_interval() - 0.02) < 1e-9,
          str(route_ctl._tick_interval()))
    route_ctl.task = None
    route_ctl.live_context.location = "Farm"
    check("农场非任务 tick 回正常", route_ctl._tick_interval() >= 1.0)

    # 11) 挨打即反击的判定 & 贴脸时先打怪、不扫全图
    hurt = ExecResult()
    hurt.message = "失败：干活时被攻击了（生命 60 → 50），已停下"
    check("被攻击结果应立刻反击", combat._should_counter(hurt))
    check("怪物贴近可被 _has_threat 捕获", combat._has_threat(3))

    class _RestMine(_Rest):
        def __init__(self, meta):
            super().__init__(meta)
            self.location_calls = 0

        def location(self, *_a, **_k):
            self.location_calls += 1
            return {}

    rest_mine = _RestMine(META_MINE)
    mine_task = MineTask(executor=_Exec(["挥了 1 下，打倒 0 只，吃了 0 次东西，生命 60/100，附近还剩 1 只"]),
                         world=None, rest=rest_mine)
    mine_task.step()
    check("贴脸怪优先 fight、不拉全图", mine_task.executor.cmds
          and mine_task.executor.cmds[0][0] == "fight" and rest_mine.location_calls == 0,
          f"cmds={[c[0] for c in mine_task.executor.cmds]} loc_calls={rest_mine.location_calls}")
    from dashboard.server import Runtime  # noqa: E402

    check("purpose 不被 user JSON 里的 diary 误判", Runtime._detect_purpose([
        {"role": "system", "content": "你是星露谷数字人的决策者。只输出一个 JSON 对象"},
        {"role": "user", "content": '{"memory": {"diary": "x"}}'},
    ]) == "")
    check("purpose 仍识别 UI/日记", (
        Runtime._detect_purpose([{"role": "system", "content": "你在星露谷的界面里做操作决策。只输出 JSON"}]) == "ui_decision"
        and Runtime._detect_purpose([{"role": "system", "content": '你是星露谷角色本人，睡前写今天的记录。只输出 JSON：{"diary":"..."}'}]) == "night_diary"
    ))

    # 12) 夸奖/应声不重规划；真指令仍重规划
    talk_ctl = StardewAgentController(rest=_Rest(META_MINE), world=None, wt_service=None, executor=None,
                                     memory=None, llm_chat_fn=None, config={})
    talk_ctl.playing = True
    talk_ctl.task = object()
    talk_ctl.push_user_suggestion("真棒")
    check("纯夸奖不打断当前任务",
          talk_ctl.pending_user_intent is None and talk_ctl.task is not None,
          f"pending={talk_ctl.pending_user_intent}")
    talk_ctl.task = None
    talk_ctl.push_user_suggestion("去砍树")
    check("真指令仍会重规划", talk_ctl.pending_user_intent == "去砍树")

    # 13) 地形动作后刷新当前地图（避免 WT 继续选已经砍掉的树）
    class _MapRest(_Rest):
        def __init__(self, meta, payload):
            super().__init__(meta)
            self.payload = payload
            self.cleared = 0

        def location(self, name, passability=True):
            return dict(self.payload)

        def clear_location_cache(self):
            self.cleared += 1

    world = WorldData()
    map_rest = _MapRest(META_MINE, {"width": 80, "height": 65, "outdoors": True,
                                    "type": "Farm", "display": "农场"})
    map_ctl = StardewAgentController(rest=map_rest, world=world, wt_service=None, executor=None,
                                    memory=None, llm_chat_fn=None, config={})
    refreshed = map_ctl._refresh_current_map("Farm", min_interval=0)
    check("地形动作后可刷新当前地图",
          refreshed and world._maps.get("Farm", {}).get("width") == 80 and map_rest.cleared == 1,
          f"map={world._maps.get('Farm')}")

    # 14) chop_tree 没有坐标时直接升级，不向 Mod 发空坐标
    prim2 = _FarmPrim()
    wt_no = WTOutputV2(
        schema_version=3, map="Farm", destination_resolution_mode="exact_local_entity",
        semantic_intent={},
        destination=DestinationSpec(map_name="Farm", area_type="resource_area", target_tile=None),
        move_strategy="none",
        arrival_action=ArrivalActionSpec(execution_owner="local_primitive",
                                         primitive_cmd="chop_tree", primitive_args={}),
        relevant_objects=[], dynamic_entities_summary=[],
        environment_summary={"target_accessibility": "unknown"},
        needs_escalation={"required": False},
    )
    no_coord_ok = prim2._run_primitive(wt_no, None, ExecResult(), None)
    check("chop_tree 无坐标直接升级", (not no_coord_ok) and not prim2.cmds)

    # 15) 刷新后 WT 的树木候选要跟着变（不再指向已经砍掉的那棵）
    from agent.grounding.wt_index import GroundedWorldIndex

    old_world = WorldData()
    old_world._maps["Farm"] = {
        "width": 80, "height": 65, "terrain_features": [{"type": "Tree", "x": 13, "y": 21}],
        "objects": [], "furniture": [],
    }
    live_rest = _MapRest(META_MINE, {
        "width": 80, "height": 65, "terrain_features": [{"type": "Tree", "x": 30, "y": 40}],
        "objects": [], "furniture": [], "type": "Farm", "display": "农场",
    })
    live_ctl = StardewAgentController(rest=live_rest, world=old_world, wt_service=None, executor=None,
                                     memory=None, llm_chat_fn=None, config={})
    live_ctl._refresh_current_map("Farm", min_interval=0)
    idx = GroundedWorldIndex(old_world)
    cands = idx._resource_candidates("tree", "Farm", {"Farm": 0})
    check("刷新后 WT 树木候选指向新树",
          bool(cands) and cands[0]["target_tile"] == [30, 40],
          str(cands[:1]))

    # 16) capability 带 kind=mine 时不能被 _start_task 误判成 MineTask
    cap_step = MacroPlanStep(step_id="s1", intent_text="清掉附近的绿色史莱姆",
                             goal_type="capability",
                             target_hint=TargetHint(kind="mine", location_hint="unknown"),
                             params={"capability": "fight", "radius": 6, "max_seconds": 20})
    cap_result = talk_ctl._start_task(cap_step)
    check("capability 不被矿洞任务截走",
          cap_result == "skipped" and cap_step.params.get("capability") == "fight")

    # 17) 显式 location_hint 未到达：先跨图，不把错误地图交给 WT
    class _TravelExec:
        def __init__(self):
            self.dests = []

        def _travel(self, dest, result, progress):
            self.dests.append(dest)
            result.message = f"到达 {dest}"
            result.steps = 1
            return True

    class _TownWorld:
        @staticmethod
        def known_maps():
            return ["Beach", "Town", "Farm"]

    travel_exec = _TravelExec()
    travel_ctl = StardewAgentController(rest=_Rest(META_MINE), world=_TownWorld(), wt_service=object(),
                                       executor=travel_exec, memory=None, llm_chat_fn=None, config={})
    travel_ctl.live_context.location = "Beach"
    town_step = MacroPlanStep(step_id="s1", intent_text="去镇上找 NPC 聊天",
                              goal_type="location_activity",
                              target_hint=TargetHint(kind="npc", location_hint="Town"))
    travel_res = travel_ctl._ground_and_execute(town_step)
    check("跨图目标先走到 location_hint",
          travel_res.mode == "travel_keep" and travel_exec.dests == ["Town"],
          f"mode={travel_res.mode} dests={travel_exec.dests}")

    # 18) 跨图 NPC：meta.npcs 只在当前地图，_track 必须回退到全局 NPC 表并实时更新坐标
    class _NpcRest:
        def npcs_and_pets(self):
            return {"npcs": [{"name": "Pierre", "location": "SeedShop", "x": 10, "y": 20}], "pets": []}

    class _TrackExec:
        rest = _NpcRest()

        def __init__(self):
            self.map = "Farm"
            self.pos = (20, 20)
            self.traveled = []

        def _meta(self):
            return {"player": {"location": self.map, "tile_x": self.pos[0], "tile_y": self.pos[1]}}

        def _find_entity(self, *args):
            return None

        def _live_entity(self, name):
            return {"name": name, "map": "SeedShop", "position": [10, 20]}

        def _travel(self, dest, result, progress):
            self.traveled.append(dest)
            self.map = dest
            self.pos = (9, 21)
            return True

        def _pos(self, meta):
            return self.pos

        def _map(self, meta):
            return self.map

        def _adjacent_stand(self, map_name, tile):
            return (10, 21)

        def _walk_to(self, stand, result, progress):
            self.pos = stand
            return True

    track_exec = _TrackExec()
    track_result = ExecResult()
    tracked = ExecutorBaseMixin._track(track_exec, "npc", "Pierre", track_result, None)
    check("跨图 NPC 能追到实时坐标",
          tracked and track_exec.traveled == ["SeedShop"] and track_exec.pos == (10, 21),
          f"tracked={tracked} traveled={track_exec.traveled} pos={track_exec.pos}")

    # 19) WT 只给静态 tile 时，NPC 也要被改写成按名字追踪
    npc_step = MacroPlanStep(step_id="s1", intent_text="找 Pierre 对话",
                             goal_type="entity_interaction",
                             target_hint=TargetHint(kind="npc", name="Pierre", location_hint="unknown"))
    npc_wt = WTOutputV2(
        schema_version=3, map="SeedShop", destination_resolution_mode="cross_map_known_entity",
        semantic_intent={},
        destination=DestinationSpec(map_name="SeedShop", area_type="npc_area", target_tile=(10, 20),
                                    target_entity_id="npc:Pierre"),
        move_strategy="cross_map_then_act",
        arrival_action=ArrivalActionSpec(execution_owner="local_primitive",
                                         primitive_cmd="interact", primitive_args={}),
        relevant_objects=[], dynamic_entities_summary=[],
        environment_summary={"target_accessibility": "unknown"},
        needs_escalation={"required": False, "reason": ""},
    )
    talk_ctl.live_context.location = "Farm"
    talk_ctl._ensure_npc_tracking(npc_wt, npc_step, {"npcs": []})
    check("NPC 静态目标改写成追踪",
          npc_wt.move_strategy == "cross_map_then_track"
          and npc_wt.destination.target_entity_id == "npc:Pierre",
          f"strategy={npc_wt.move_strategy} entity={npc_wt.destination.target_entity_id}")

    # 20) 泛化“找个人聊聊”：用当前地图最近的 NPC 补名字
    generic_step = MacroPlanStep(step_id="s2", intent_text="去镇上找个人聊聊",
                                 goal_type="entity_interaction",
                                 target_hint=TargetHint(kind="npc", name=None, location_hint="Town"))
    generic_wt = WTOutputV2(
        schema_version=3, map="Town", destination_resolution_mode="exact_local_entity",
        semantic_intent={},
        destination=DestinationSpec(map_name="Town", area_type="npc_area", target_tile=(12, 8)),
        move_strategy="move_to_tile",
        arrival_action=ArrivalActionSpec(execution_owner="local_primitive",
                                         primitive_cmd="explore", primitive_args={}),
        relevant_objects=[], dynamic_entities_summary=[],
        environment_summary={"target_accessibility": "unknown"},
        needs_escalation={"required": False, "reason": ""},
    )
    talk_ctl.live_context.location = "Town"
    talk_ctl._ensure_npc_tracking(generic_wt, generic_step,
                                  {"npcs": [{"name": "Penny", "location": "Town", "x": 14, "y": 8}],
                                   "player": {"tile_x": 12, "tile_y": 8}})
    check("泛化找 NPC 补成最近的人",
          generic_wt.destination.target_entity_id == "npc:Penny"
          and generic_wt.move_strategy == "track_entity"
          and generic_wt.destination.target_tile is None,
          f"entity={generic_wt.destination.target_entity_id} strategy={generic_wt.move_strategy}")

    # 21) WT 误报“背包缺少斧”时，真实有工具就修复，不让主 LLM 空转
    class _ToolExec:
        def _has_tool(self, token):
            return token in ("axe", "pickaxe", "wateringcan", "fishingrod")

    talk_ctl.executor = _ToolExec()
    false_wt = WTOutputV2(
        schema_version=3, map="Farm", destination_resolution_mode="escalate_to_main_llm",
        semantic_intent={},
        destination=DestinationSpec(map_name="Farm", area_type="resource_area", target_tile=(40, 20)),
        move_strategy="none",
        arrival_action=ArrivalActionSpec(execution_owner="escalate_main_llm",
                                         primitive_cmd="none",
                                         escalation_reason="背包缺少斧，无法执行 chop_tree"),
        relevant_objects=[], dynamic_entities_summary=[],
        environment_summary={"target_accessibility": "unknown"},
        needs_escalation={"required": True, "reason": "背包缺少斧，无法执行 chop_tree"},
    )
    false_step = MacroPlanStep(step_id="s1", intent_text="砍树",
                               goal_type="location_activity",
                               target_hint=TargetHint(kind="tree", location_hint="Farm"))
    talk_ctl._repair_false_tool_escalation(false_wt, false_step)
    check("WT 假缺斧有 tile 时修复",
          false_wt.arrival_action.primitive_cmd == "chop_tree"
          and not false_wt.needs_escalation.get("required"),
          f"cmd={false_wt.arrival_action.primitive_cmd} esc={false_wt.needs_escalation}")

    water_wt = WTOutputV2(
        schema_version=3, map="Farm", destination_resolution_mode="escalate_to_main_llm",
        semantic_intent={},
        destination=DestinationSpec(map_name=None, area_type="escalate", target_tile=None),
        move_strategy="none",
        arrival_action=ArrivalActionSpec(execution_owner="escalate_main_llm",
                                         primitive_cmd="none",
                                         escalation_reason="背包缺少喷壶，无法执行 refill_can"),
        relevant_objects=[], dynamic_entities_summary=[],
        environment_summary={"target_accessibility": "unknown"},
        needs_escalation={"required": True, "reason": "背包缺少喷壶，无法执行 refill_can"},
    )
    water_step = MacroPlanStep(step_id="s2", intent_text="灌水",
                               goal_type="location_activity",
                               target_hint=TargetHint(kind="water_source", location_hint="Farm"))
    talk_ctl.live_context.location = "Farm"
    talk_ctl._repair_false_tool_escalation(water_wt, water_step)
    check("WT 假缺喷壶可无 tile 灌水",
          water_wt.arrival_action.primitive_cmd == "refill_can"
          and water_wt.destination.map_name == "Farm"
          and not water_wt.needs_escalation.get("required"),
          f"cmd={water_wt.arrival_action.primitive_cmd} map={water_wt.destination.map_name}")

    # 22) 联机客机 location_hint=FarmHouse：映射成自己的小屋后不能无限 travel_keep
    class _GuestWorld:
        @staticmethod
        def known_maps():
            return ["Farm", "FarmHouse", "FarmHouseb2e8501d"]

        @staticmethod
        def map_payload(_name):
            return {}

    class _RejectWT:
        @staticmethod
        def ground_step(*_a, **_k):
            raise WTError("guest-loop-test")

    class _GuestTravelExec:
        def __init__(self, ctl):
            self.ctl = ctl
            self.dests = []

        def _travel(self, dest, result, progress):
            self.dests.append(dest)
            # 真实游戏里跨图成功后玩家就落在自己小屋里；下个 tick 快照会刷新到这张图。
            self.ctl.live_context.location = "FarmHouseb2e8501d"
            result.message = f"到达 {dest}"
            result.steps = 1
            return True

    guest_ctl = StardewAgentController(rest=_Rest(META_MINE), world=_GuestWorld(),
                                       wt_service=_RejectWT(), executor=None,
                                       memory=None, llm_chat_fn=None, config={})
    guest_ctl.mp._meta = {"is_host": False, "home_map": "FarmHouseb2e8501d"}
    guest_exec = _GuestTravelExec(guest_ctl)
    guest_ctl.executor = guest_exec
    guest_ctl.live_context.location = "Farm"
    guest_step = MacroPlanStep(step_id="g1", intent_text="回屋看电视",
                               goal_type="location_activity",
                               target_hint=TargetHint(kind="tv", location_hint="FarmHouse"))
    first_travel = guest_ctl._ground_and_execute(guest_step)
    second = guest_ctl._ground_and_execute(guest_step)
    for _ in range(5):
        last = guest_ctl._ground_and_execute(guest_step)
    guest_ctl.mp._meta = {}
    check("客机 FarmHouse 只预跨图一次并映射到自己的小屋",
          first_travel.mode == "travel_keep" and guest_exec.dests == ["FarmHouseb2e8501d"],
          f"mode={first_travel.mode} dests={guest_exec.dests}")
    check("客机进小屋后不再无限 travel_keep",
          second.mode == "wt_reject" and last.mode == "wt_reject"
          and len(guest_exec.dests) == 1,
          f"second={second.mode} last={last.mode} dests={guest_exec.dests}")

    # 23) 室内 WT 假缺喷壶：不能在屋里灌水，改去真实水边（Farm）
    class _WaterWorld:
        fishing = {"Farm": [{"stand": [10, 20], "dir": 2, "clear": 1}]}

    water_ctl = StardewAgentController(rest=_Rest(META_MINE), world=_WaterWorld(),
                                       wt_service=object(), executor=None,
                                       memory=None, llm_chat_fn=None, config={})
    water_ctl.executor = _ToolExec()
    water_ctl.live_context.location = "FarmHouse"
    indoor_wt = WTOutputV2(
        schema_version=3, map="FarmHouse", destination_resolution_mode="escalate_to_main_llm",
        semantic_intent={},
        destination=DestinationSpec(map_name="FarmHouse", area_type="escalate", target_tile=None),
        move_strategy="none",
        arrival_action=ArrivalActionSpec(execution_owner="escalate_main_llm",
                                         primitive_cmd="none",
                                         escalation_reason="背包缺少喷壶，无法执行 refill_can"),
        relevant_objects=[], dynamic_entities_summary=[],
        environment_summary={"target_accessibility": "unknown"},
        needs_escalation={"required": True, "reason": "背包缺少喷壶，无法执行 refill_can"},
    )
    indoor_step = MacroPlanStep(step_id="s3", intent_text="灌水", goal_type="location_activity",
                                target_hint=TargetHint(kind="water_source", location_hint="FarmHouse"))
    water_ctl._repair_false_tool_escalation(indoor_wt, indoor_step)
    check("室内假缺喷壶自动回 Farm 灌水",
          indoor_wt.arrival_action.primitive_cmd == "refill_can"
          and indoor_wt.destination.map_name == "Farm"
          and indoor_wt.destination_resolution_mode == "cross_map_known_entity"
          and indoor_wt.move_strategy == "cross_map_then_act"
          and not indoor_wt.needs_escalation.get("required"),
          f"cmd={indoor_wt.arrival_action.primitive_cmd} map={indoor_wt.destination.map_name} "
          f"mode={indoor_wt.destination_resolution_mode} strategy={indoor_wt.move_strategy}")

    # 24) 砍树升级时 target_tile 为 None：从真实世界索引补最近的树格
    class _TreeIndex:
        @staticmethod
        def _map_objects(name):
            if name == "Farm":
                return {"trees": [{"x": 30, "y": 40}, {"x": 13, "y": 21}], "rocks": []}
            return {}

    class _TreeWT:
        world_index = _TreeIndex()

    tree_ctl = StardewAgentController(rest=_Rest(META_MINE), world=_WaterWorld(),
                                      wt_service=_TreeWT(), executor=None,
                                      memory=None, llm_chat_fn=None, config={})
    tree_ctl.executor = _ToolExec()
    tree_ctl.live_context.location = "Farm"
    no_tile_wt = WTOutputV2(
        schema_version=3, map="Farm", destination_resolution_mode="escalate_to_main_llm",
        semantic_intent={},
        destination=DestinationSpec(map_name="Farm", area_type="resource_area", target_tile=None),
        move_strategy="none",
        arrival_action=ArrivalActionSpec(execution_owner="escalate_main_llm",
                                         primitive_cmd="none",
                                         escalation_reason="背包缺少斧，无法执行 chop_tree"),
        relevant_objects=[], dynamic_entities_summary=[],
        environment_summary={"target_accessibility": "unknown"},
        needs_escalation={"required": True, "reason": "背包缺少斧，无法执行 chop_tree"},
    )
    no_tile_step = MacroPlanStep(step_id="s4", intent_text="砍树", goal_type="location_activity",
                                 target_hint=TargetHint(kind="tree", location_hint="Farm"))
    tree_ctl._repair_false_tool_escalation(
        no_tile_wt, no_tile_step, {"player": {"tile_x": 12, "tile_y": 20}})
    check("砍树 target_tile=None 时补最近真实树格",
          no_tile_wt.arrival_action.primitive_cmd == "chop_tree"
          and tuple(no_tile_wt.destination.target_tile or ()) == (13, 21)
          and no_tile_wt.map == "Farm"
          and not no_tile_wt.needs_escalation.get("required"),
          f"tile={no_tile_wt.destination.target_tile} cmd={no_tile_wt.arrival_action.primitive_cmd}")

    # 24b) 真实场景：kind=crop（浇水），WT 却写“背包缺少喷壶，无法执行 refill_can”
    crop_ctl = StardewAgentController(rest=_Rest(META_MINE), world=_WaterWorld(),
                                      wt_service=object(), executor=None,
                                      memory=None, llm_chat_fn=None, config={})
    crop_ctl.executor = _ToolExec()
    crop_ctl.live_context.location = "FarmHouse"
    crop_wt = WTOutputV2(
        schema_version=3, map="FarmHouse", destination_resolution_mode="escalate_to_main_llm",
        semantic_intent={},
        destination=DestinationSpec(map_name="FarmHouse", area_type="escalate", target_tile=None),
        move_strategy="none",
        arrival_action=ArrivalActionSpec(execution_owner="escalate_main_llm", primitive_cmd="none",
                                         escalation_reason="背包缺少喷壶，无法执行 refill_can，交主 LLM 决定补工具或改计划"),
        relevant_objects=[], dynamic_entities_summary=[],
        environment_summary={"target_accessibility": "unknown"},
        needs_escalation={"required": True,
                          "reason": "背包缺少喷壶，无法执行 refill_can，交主 LLM 决定补工具或改计划"},
    )
    crop_step = MacroPlanStep(step_id="s5", intent_text="给12块地浇水",
                              goal_type="location_activity",
                              target_hint=TargetHint(kind="crop", location_hint="FarmHouse"))
    crop_ctl._repair_false_tool_escalation(
        crop_wt, crop_step, {"player": {"tile_x": 5, "tile_y": 5},
                             "inventory": [{"name": "喷壶", "count": 1}]})
    check("kind=crop 浇水按语义修成 water_crops（不是 refill_can）",
          crop_wt.arrival_action.primitive_cmd == "water_crops"
          and crop_wt.destination.map_name == "Farm"
          and not crop_wt.needs_escalation.get("required"),
          f"cmd={crop_wt.arrival_action.primitive_cmd} map={crop_wt.destination.map_name}")

    # 24c) 非浇水 crop（收获）不修成 refill_can；water_shore 才按钓鱼修
    harvest_wt = WTOutputV2(
        schema_version=3, map="Farm", destination_resolution_mode="escalate_to_main_llm",
        semantic_intent={},
        destination=DestinationSpec(map_name="Farm", area_type="escalate", target_tile=None),
        move_strategy="none",
        arrival_action=ArrivalActionSpec(execution_owner="escalate_main_llm", primitive_cmd="none",
                                         escalation_reason="背包缺少喷壶，无法执行 refill_can，交主 LLM 决定补工具或改计划"),
        relevant_objects=[], dynamic_entities_summary=[],
        environment_summary={"target_accessibility": "unknown"},
        needs_escalation={"required": True,
                          "reason": "背包缺少喷壶，无法执行 refill_can，交主 LLM 决定补工具或改计划"},
    )
    harvest_step = MacroPlanStep(step_id="s6", intent_text="收获防风草",
                                 goal_type="location_activity",
                                 target_hint=TargetHint(kind="crop", location_hint="Farm"))
    crop_ctl._repair_false_tool_escalation(
        harvest_wt, harvest_step, {"inventory": [{"name": "喷壶", "is_tool": True}]})
    check("非浇水 crop 不强行改成 refill_can",
          harvest_wt.arrival_action.primitive_cmd == "none"
          and harvest_wt.needs_escalation.get("required"),
          f"cmd={harvest_wt.arrival_action.primitive_cmd} esc={harvest_wt.needs_escalation}")

    fish_ctl = StardewAgentController(rest=_Rest(META_MINE), world=_WaterWorld(),
                                      wt_service=object(), executor=None,
                                      memory=None, llm_chat_fn=None, config={})
    fish_ctl.executor = _ToolExec()
    fish_ctl.live_context.location = "Farm"
    fish_wt = WTOutputV2(
        schema_version=3, map="Farm", destination_resolution_mode="escalate_to_main_llm",
        semantic_intent={},
        destination=DestinationSpec(map_name="Farm", area_type="escalate", target_tile=None),
        move_strategy="none",
        arrival_action=ArrivalActionSpec(execution_owner="escalate_main_llm", primitive_cmd="none",
                                         escalation_reason="背包缺少喷壶，无法执行 fish，交主 LLM 决定补工具或改计划"),
        relevant_objects=[], dynamic_entities_summary=[],
        environment_summary={"target_accessibility": "unknown"},
        needs_escalation={"required": True,
                          "reason": "背包缺少喷壶，无法执行 fish，交主 LLM 决定补工具或改计划"},
    )
    fish_step = MacroPlanStep(step_id="s7", intent_text="去农场水边钓鱼",
                              goal_type="location_activity",
                              target_hint=TargetHint(kind="water_shore", location_hint="Farm"))
    fish_ctl._repair_false_tool_escalation(fish_wt, fish_step, {"player": {"has_rod": True},
                                                                 "inventory": []})
    check("water_shore 按 kind 修成 fish（不被误报的喷壶带偏）",
          fish_wt.arrival_action.primitive_cmd == "fish"
          and fish_wt.destination.map_name == "Farm"
          and not fish_wt.needs_escalation.get("required"),
          f"cmd={fish_wt.arrival_action.primitive_cmd} map={fish_wt.destination.map_name}")

    # 24d) 全链路：_ground_and_execute 收到假缺喷壶的升级，必须修复并真正执行 refill_can
    class _FullWorld:
        fishing = {"Farm": [{"stand": [10, 20], "dir": 2, "clear": 1}]}

        @staticmethod
        def known_maps():
            return ["Farm", "FarmHouse"]

        @staticmethod
        def map_payload(_name):
            return {}

    chain_wt = WTOutputV2(
        schema_version=3, map="FarmHouse", destination_resolution_mode="escalate_to_main_llm",
        semantic_intent={},
        destination=DestinationSpec(map_name="FarmHouse", area_type="escalate", target_tile=None),
        move_strategy="none",
        arrival_action=ArrivalActionSpec(execution_owner="escalate_main_llm", primitive_cmd="none",
                                         escalation_reason="背包缺少喷壶，无法执行 refill_can，交主 LLM 决定补工具或改计划"),
        relevant_objects=[], dynamic_entities_summary=[],
        environment_summary={"target_accessibility": "unknown"},
        needs_escalation={"required": True,
                          "reason": "背包缺少喷壶，无法执行 refill_can，交主 LLM 决定补工具或改计划"},
    )

    class _EscalateWT:
        @staticmethod
        def ground_step(*_a, **_k):
            return chain_wt, SimpleNamespace(valid=True, errors=[])

    class _FullExec:
        def __init__(self):
            self.executed = []

        @staticmethod
        def _has_tool(token):
            return token in ("axe", "pickaxe", "wateringcan", "fishingrod")

        def execute(self, wt, step, on_progress=None):
            self.executed.append((wt.arrival_action.primitive_cmd, wt.destination.map_name))
            return ExecResult(ok=True, action=wt.arrival_action.primitive_cmd, steps=1)

    chain_rest = _Rest({**META_MINE, "player": {"location": "FarmHouse", "tile_x": 5, "tile_y": 5},
                        "inventory": [{"name": "喷壶", "count": 1, "is_tool": True}]})
    chain_exec = _FullExec()
    chain_ctl = StardewAgentController(rest=chain_rest, world=_FullWorld(), wt_service=_EscalateWT(),
                                       executor=chain_exec, memory=None, llm_chat_fn=None, config={})
    chain_ctl.live_context.location = "FarmHouse"
    chain_out = chain_ctl._ground_and_execute(crop_step)
    check("假缺喷壶升级在 _ground_and_execute 全链路被修复执行",
          chain_out.ok and chain_exec.executed == [("water_crops", "Farm")],
          f"executed={chain_exec.executed} out={chain_out.to_dict()}")

    # 24e) 新档无鱼竿：pet 仍喂训练分布的满工具/True；water_shore 本地拦下不调 WT
    class _BaselineWorld:
        @staticmethod
        def known_maps():
            return ["Farm"]

        @staticmethod
        def map_payload(_name):
            return {"objects": []}

    class _CaptureWT:
        def __init__(self):
            self.calls = []
            self.out = WTOutputV2(
                schema_version=3, map="Farm", destination_resolution_mode="exact_local_entity",
                semantic_intent={},
                destination=DestinationSpec(map_name="Farm", area_type="pet_area",
                                            target_tile=[10, 9], target_entity_id="pet:Apples"),
                move_strategy="track_entity",
                arrival_action=ArrivalActionSpec(execution_owner="local_primitive",
                                                 primitive_cmd="pet_animal", primitive_args={}),
                relevant_objects=[], dynamic_entities_summary=[],
                environment_summary={"target_accessibility": "unknown"},
                needs_escalation={"required": False, "reason": ""},
            )

        def ground_step(self, step, current_map, pos, weather, clock, tools,
                        local_objs, local_ents, extra):
            self.calls.append({"tools": list(tools), "has_rod": extra.get("has_rod")})
            return self.out, SimpleNamespace(valid=True, errors=[])

    class _BaselineExec:
        @staticmethod
        def _has_tool(token):
            return token in ("axe", "pickaxe", "wateringcan")

        @staticmethod
        def execute(*_a, **_k):
            return ExecResult(ok=True, action="pet_animal", steps=1)

    baseline_rest = _Rest({
        "game": {"year": 1, "season": "spring", "day": 3, "time": 900},
        "player": {"location": "Farm", "tile_x": 10, "tile_y": 10, "has_rod": False,
                   "inventory_slots": 12, "used_slots": 5},
        "inventory": [{"name": "斧头", "is_tool": True}, {"name": "锄头", "is_tool": True},
                      {"name": "喷壶", "is_tool": True}, {"name": "十字镐", "is_tool": True},
                      {"name": "镰刀", "is_tool": True}],
        "pets": [{"name": "Apples", "location": "Farm", "x": 10, "y": 9}],
        "npcs": [],
    })
    capture_wt = _CaptureWT()
    baseline_ctl = StardewAgentController(rest=baseline_rest, world=_BaselineWorld(),
                                          wt_service=capture_wt, executor=_BaselineExec(),
                                          memory=None, llm_chat_fn=None, config={})
    baseline_ctl.live_context.location = "Farm"
    pet_step = MacroPlanStep(step_id="s8", intent_text="摸摸Apples",
                             goal_type="entity_interaction",
                             target_hint=TargetHint(kind="pet", name="Apples", location_hint="Farm"))
    baseline_ctl._ground_step(pet_step)
    check("无鱼竿新档 pet 仍喂训练分布的满工具 + has_rod=True",
          capture_wt.calls and capture_wt.calls[0]["tools"] == list(baseline_ctl._WT_BASELINE_TOOLS)
          and capture_wt.calls[0]["has_rod"] is True,
          str(capture_wt.calls[:1]))

    calls_before = len(capture_wt.calls)
    shore_step = MacroPlanStep(step_id="s9", intent_text="去农场水边钓鱼",
                               goal_type="location_activity",
                               target_hint=TargetHint(kind="water_shore", location_hint="Farm"))
    blocked = False
    blocked_msg = ""
    try:
        baseline_ctl._ground_step(shore_step)
    except WTError as exc:
        blocked = True
        blocked_msg = str(exc)
    check("无鱼竿 water_shore 在本地拦下、不调 WT",
          blocked and "鱼竿" in blocked_msg and len(capture_wt.calls) == calls_before,
          f"blocked={blocked} msg={blocked_msg[:80]} calls={len(capture_wt.calls)}")

    # 25) 联机热同步：过门不触发，只有在家地图且超过 interval 才刷当前图
    class _SyncRest:
        def __init__(self):
            self.location_calls = []
            self.graph_calls = 0

        def location(self, name, passability=True):
            self.location_calls.append((name, bool(passability)))
            return {"width": 20, "height": 20, "type": "X", "display": name}

        def world_graph(self):
            self.graph_calls += 1
            return {"nodes": [{"name": "Farm"}], "edges": []}

        def clear_location_cache(self):
            pass

    def _mp_meta(day, loc):
        return {"game": {"year": 1, "season": "spring", "day": day},
                "player": {"location": loc}}

    mp = MultiplayerSync()
    mp.settings = SimpleNamespace(enabled=True, world_sync_interval_sec=120, default_mode="hybrid")
    mp._meta = {"is_host": False, "home_map": "FarmHouseb2e8501d",
                "houses": [{"id": "cabin", "map": "FarmHouseb2e8501d", "owner": "Me", "is_mine": True}]}
    sync_rest = _SyncRest()
    sync_world = WorldData()
    force_out = mp.maybe_sync(sync_rest, sync_world, None, _mp_meta(1, "Farm"), force=True)
    calls_after_force = len(sync_rest.location_calls)
    graphs_after_force = sync_rest.graph_calls
    door_out = mp.maybe_sync(sync_rest, sync_world, None, _mp_meta(1, "Town"))
    mp._last_sync -= 121.0
    town_out = mp.maybe_sync(sync_rest, sync_world, None, _mp_meta(1, "Town"))
    no_door_pull = (len(sync_rest.location_calls) == calls_after_force
                    and sync_rest.graph_calls == graphs_after_force)
    mp._last_sync -= 121.0
    farm_out = mp.maybe_sync(sync_rest, sync_world, None, _mp_meta(1, "Farm"))
    farm_calls = sync_rest.location_calls[calls_after_force:]
    check("过门/在镇上不触发 mp_sync 全量拉图",
          force_out.get("graph") and door_out.get("skipped") and town_out.get("skipped") == "off_home"
          and no_door_pull,
          f"door={door_out.get('skipped')} town={town_out.get('skipped')} calls={len(sync_rest.location_calls)}")
    check("回到 Farm 且超 interval 只刷当前图",
          farm_out.get("ok") and farm_calls == [("Farm", True)]
          and sync_rest.graph_calls == graphs_after_force,
          f"calls={farm_calls} graph_calls={sync_rest.graph_calls}")

    # 26) 升级冷却：同一 kind 的失败换措辞也要共享冷却，且命中时清空队列
    esc_ctl = StardewAgentController(
        rest=_Rest(META_MINE), world=None, wt_service=None, executor=None, memory=None,
        llm_chat_fn=lambda _msgs: '{"mode":"wait","thought":"先等等","mood":"平静","plan_steps":[]}',
        config={})
    esc_ctl.playing = True
    esc_ctl._current_step_kind = "tree"
    boom = ExecResult(ok=False, mode="exec_fail", needs_escalation=True,
                      escalation_reason="背包缺少斧，无法执行 chop_tree")
    esc_ctl._escalate(boom)
    esc_ctl.macro_queue = [mk_step("回家睡觉", "home")]
    esc_ctl._escalate_until = time.time() + 10.0
    esc_ctl._idle_until = 0.0
    # 小模型换个措辞（喷壶/fish）但仍是同一个 kind：必须命中同一冷却，而不是重新规划
    variant = ExecResult(ok=False, mode="exec_fail", needs_escalation=True,
                         escalation_reason="背包缺少喷壶，无法执行 fish")
    esc_ctl._escalate(variant)
    check("升级冷却按 kind 归并、命中时清空队列",
          not esc_ctl.macro_queue and abs(esc_ctl._idle_until - esc_ctl._escalate_until) < 1e-6,
          f"queue={len(esc_ctl.macro_queue)} idle={esc_ctl._idle_until} until={esc_ctl._escalate_until}")

    # 27) 站格排序：正交 4 邻（到目标距离 1）必须排在斜角（距离 2）之前
    class _StandRest:
        def __init__(self):
            self.payload = {
                "width": 7, "height": 7,
                "passability": [[True] * 7 for _ in range(7)],
                "objects": [], "terrain_features": [],
            }

        @staticmethod
        def state():
            return {"meta": {"player": {"tile_x": 3, "tile_y": 3}}}

        def location_cached(self, _name, timeout=3.0):
            return dict(self.payload)

    class _StandExec(ExecutorBaseMixin):
        def __init__(self):
            super().__init__(_StandRest(), None)

    stand_exec = _StandExec()
    stands = stand_exec._adjacent_stands("Farm", (3, 3))
    orthogonal = {(3, 2), (2, 3), (4, 3), (3, 4)}
    check("斜角不抢正交 4 邻",
          len(stands) >= 4 and {tuple(s) for s in stands[:4]} == orthogonal,
          str(stands[:6]))

    # 28) 刚同步过（旧 15s 窗口）：地形动作成功后仍必须 force 刷新当前图
    class _ForceRest:
        def __init__(self):
            self.location_calls = 0
            self.cleared = 0

        def location(self, _name, passability=True):
            self.location_calls += 1
            return {"width": 10, "height": 10, "type": "Farm", "display": "Farm"}

        def clear_location_cache(self):
            self.cleared += 1

        @staticmethod
        def state():
            return {"meta": {"player": {"location": "Farm"}}}

    force_world = WorldData()
    force_rest = _ForceRest()
    force_ctl = StardewAgentController(rest=force_rest, world=force_world, wt_service=None,
                                       executor=None, memory=None, llm_chat_fn=None, config={})
    force_ctl.live_context.location = "Farm"
    force_world.mark_synced("Farm")
    skipped = force_ctl._refresh_current_map("Farm", min_interval=0.5, force=False)
    calls_after_skip = force_rest.location_calls
    force_ctl._after_action_refresh(ExecResult(ok=True, action="chop_tree"))
    check("刚同步后地形动作仍强制刷新当前图",
          (not skipped) and calls_after_skip == 0 and force_rest.location_calls == 1,
          f"skipped={skipped} calls={force_rest.location_calls}")

    # 29) 联机预算耗尽：白天队友干活时回屋轻待命不阻塞；队友上床或到 22:00 立刻上床睡
    class _BudgetRest:
        def __init__(self, clock=1400, host_in_bed=False):
            self.loc = "Farm"
            self.clock = clock
            self.host_in_bed = host_in_bed
            self.commands = []

        def state(self):
            return {
                "ready": True,
                "save": "mp_test",
                "meta": {
                    "game": {"year": 1, "season": "spring", "day": 9, "time": self.clock},
                    "player": {"location": self.loc, "tile_x": 5, "tile_y": 5,
                               "health": 100, "max_health": 100, "energy": 200, "max_energy": 270},
                    "inventory": [],
                    "pets": [{"name": "Apples", "location": "FarmHouse", "x": 8, "y": 8, "petted_today": False}],
                    "multiplayer": {
                        "is_host": False,
                        "mode": "hybrid",
                        "home_map": "FarmHouse_me",
                        "players": [
                            {"name": "Me", "is_host": False, "is_me": True, "map": self.loc, "pos": [5, 5], "in_bed": False},
                            {"name": "Friend", "is_host": True, "is_me": False, "map": "Farm", "pos": [20, 20], "in_bed": self.host_in_bed},
                        ],
                        "houses": [],
                        "chat_inbox": {"seq": 0, "unread": []},
                        "ready_check": {"active": False},
                    },
                },
            }

        def command(self, tool, args, timeout=60.0, **kw):
            self.commands.append((tool, args))
            return {"ok": True, "result": "成功：上床睡觉了"}

        def events(self):
            return []

        def get(self, *_a, **_k):
            return {"ok": True}

    class _BudgetExec:
        def __init__(self, rest):
            self.rest = rest
            self.traveled = []

        def _travel(self, dest, result, progress=None, exact_map=False):
            self.traveled.append((dest, exact_map))
            self.rest.loc = dest
            return True

    b_rest = _BudgetRest(clock=1400, host_in_bed=False)
    b_exec = _BudgetExec(b_rest)
    b_ctl = StardewAgentController(rest=b_rest, world=None, wt_service=None,
                                   executor=b_exec, memory=None,
                                   llm_chat_fn=lambda _m: "{}", config={})
    b_ctl.mp.update(b_rest.state()["meta"])
    brief_pets = b_ctl._state_brief().get("pets") or []
    check("未摸宠物不输出 petted_today=False 打卡灯",
          len(brief_pets) == 1 and "petted_today" not in brief_pets[0],
          str(brief_pets))

    b_ctl.live_context.day_stamp = "Y1-spring-09"
    b_ctl.ledger.start_day("Y1-spring-09")
    b_ctl.ledger.calls_today = b_ctl.max_llm_calls_day
    b_ctl._request_macro_plan()
    check("联机白天队友干活：回屋待命、不阻塞调 sleep",
          b_exec.traveled == [("FarmHouse_me", True)]
          and b_ctl._budget_waiting_bed is True
          and not b_rest.commands,
          f"traveled={b_exec.traveled} waiting={b_ctl._budget_waiting_bed} cmds={b_rest.commands}")

    # 队友还在干活且还是白天：tick 保持待命，不发 sleep
    b_ctl._live_refresh_ts = time.time()
    out_wait = b_ctl.tick()
    check("待命期间白天 tick 轻量保持等待",
          out_wait.get("budget_waiting_bed") is True and not b_rest.commands,
          str(out_wait))

    # 队友一上床：下一 tick 立刻跟睡
    b_rest.host_in_bed = True
    out_sleep = b_ctl.tick()
    check("队友上床后下一 tick 立刻触发 sleep",
          out_sleep.get("budget_sleep") is True
          and b_rest.commands == [("sleep", {"house": "FarmHouse_me"})]
          and b_ctl._budget_waiting_bed is False,
          f"out={out_sleep} cmds={b_rest.commands}")

    # 挂机服务器场景：host 一直不在床，到 22:00 自动上床
    b_rest2 = _BudgetRest(clock=2200, host_in_bed=False)
    b_rest2.loc = "FarmHouse_me"
    b_ctl._budget_sleep_ts = 0.0
    b_ctl._budget_waiting_bed = True
    b_ctl.rest = b_rest2
    b_ctl.mp.update(b_rest2.state()["meta"])
    out_late = b_ctl.tick()
    check("晚间 22:00 即使挂机服 host 未上床也自动睡",
          out_late.get("budget_sleep") is True
          and b_rest2.commands == [("sleep", {"house": "FarmHouse_me"})],
          f"out={out_late} cmds={b_rest2.commands}")
    b_ctl.mp._meta = {}

    # 30) 界面关闭后 last_ui.cleared 置 True，历史文本剥离 MCP 指令尾注；未知 capability 跨名归并冷却
    class _UiCleanRest:
        def __init__(self):
            self.menu = {
                "type": "Dialogue",
                "menu_seq": 1,
                "is_question": False,
                "options": [],
                "text": (
                    "正在播放剧情/节日事件（可以用 skip_event 跳过）。剧情中出现对话时用 dialogue 推进。\n"
                    "对话框（马龙）：你就是新来的农夫吧，拿着这把生锈的剑。\n"
                    "（用 dialogue 不带参数继续/关闭对话）"
                ),
            }

        def state(self):
            return {
                "ready": True,
                "save": "ui_test",
                "meta": {
                    "game": {"year": 1, "season": "spring", "day": 10, "time": 1350},
                    "player": {"location": "Mine", "tile_x": 10, "tile_y": 10,
                               "health": 100, "max_health": 100, "energy": 200, "max_energy": 270},
                    "inventory": [],
                    "menu": dict(self.menu),
                },
            }

        def command(self, tool, args, timeout=60.0, **kw):
            if tool == "dialogue":
                self.menu = {}
            return {"ok": True, "result": "对话已推进"}

        def events(self):
            return []

        def get(self, *_a, **_k):
            return {"ok": True}

    ui_rest = _UiCleanRest()
    ui_ctl = StardewAgentController(rest=ui_rest, world=None, wt_service=None,
                                    executor=None, memory=None,
                                    llm_chat_fn=lambda _m: '{"mode":"wait","thought":"好","mood":"平静","plan_steps":[]}',
                                    config={})
    ui_ctl._handle_ui(ui_rest.menu, ui_rest.state()["meta"])
    check("对话读完关闭后 last_ui.cleared=True 且剥离 MCP 指令尾注",
          ui_ctl._last_ui.get("cleared") is True
          and "拿着这把生锈的剑" in ui_ctl._last_dialogue
          and "skip_event" not in ui_ctl._last_dialogue
          and "用 dialogue" not in ui_ctl._last_dialogue
          and "use" not in ui_ctl._last_ui.get("text", ""),
          f"cleared={ui_ctl._last_ui.get('cleared')} dlg={ui_ctl._last_dialogue!r}")

    # 未知 capability 交替 dialogue / skip_event 必须命中同一全局冷却（不带 kind）
    ui_ctl._current_step_kind = "npc"
    ui_ctl._escalate(ExecResult(ok=False, mode="dialogue", needs_escalation=True,
                                escalation_reason="未知/已删除的 capability：'dialogue'"))
    ui_ctl._current_step_kind = "mine"
    ui_ctl.macro_queue = [mk_step("回农场", "debris")]
    ui_ctl._escalate(ExecResult(ok=False, mode="skip_event", needs_escalation=True,
                                escalation_reason="未知/已删除的 capability：'skip_event'"))
    check("未知 capability 交替不同名/kind 共享全局冷却并清队列",
          ui_ctl._last_escalation == "unknown_capability"
          and not ui_ctl.macro_queue
          and ui_ctl._idle_until >= ui_ctl._escalate_until > time.time(),
          f"key={ui_ctl._last_escalation} queue={len(ui_ctl.macro_queue)} idle={ui_ctl._idle_until}")

    # 未知 capability 冷却过期后再次触发（streak=2）：loop_guard 必须禁止编造，不反向诱导改用 capability
    ui_ctl._escalate_until = 0.0
    ui_ctl._escalate(ExecResult(ok=False, mode="skip_event", needs_escalation=True,
                                escalation_reason="未知/已删除的 capability：'skip_event'"))
    check("未知 capability streak>=2 时 loop_guard 禁止编造且不反向诱导",
          "严禁编造" in ui_ctl._loop_guard_notice
          and "请改用 capability" not in ui_ctl._loop_guard_notice,
          repr(ui_ctl._loop_guard_notice))

    # 信件/商店/通用菜单历史尾注同样被剥离
    from agent.control.ctl_ui import _clean_ui_history_text
    sample_letter = (
        "信件：明天来海滩拿鱼竿。\n"
        "（读完用 close_menu 关闭，附带物品和任务会自动收下）\n"
        "商店界面（SeedShop）。你的钱：100g。用 buy 购买、sell 出售、close_menu 离开。\n"
        "可点击的元素（menu_click 传序号）："
    )
    cleaned_letter = _clean_ui_history_text(sample_letter)
    check("信件/商店/菜单的 MCP 工具提示均从历史摘要剥离",
          "明天来海滩拿鱼竿" in cleaned_letter
          and "close_menu" not in cleaned_letter
          and "menu_click" not in cleaned_letter
          and "用 buy" not in cleaned_letter,
          repr(cleaned_letter))

    # 31) 联机聊天防洗脑：每条消息只作 unread 呈现一次 + 跨天清零 + 挂机服 !event 广播不打断
    from types import SimpleNamespace as _NS
    from agent.social.mp_sync import is_auto_server_broadcast, get_mp_sync as _get_mp_sync
    from agent.social.mp_director import MpDirector
    mp_test = MultiplayerSync()
    mp_meta = {
        "game": {"year": 1, "season": "spring", "day": 13},
        "multiplayer": {
            "is_host": False,
            "mode": "hybrid",
            "home_map": "FarmHouse_me",
            "players": [
                {"name": "Me", "is_host": False, "is_me": True, "map": "Farm", "pos": [10, 10]},
                {"name": "Host", "is_host": True, "is_me": False, "map": "Town", "pos": [20, 20]},
            ],
            "houses": [],
            "chat_inbox": {
                "seq": 1,
                "unread": ["[春13 09:00] 💬 Host（主机）对你说：彩蛋节 5 分钟后开始，输入 !event 可提前开"],
            },
        },
    }
    mp_test.update(mp_meta)
    peek1 = mp_test.chat_for_brief("Y1-spring-13")
    peek2 = mp_test.chat_for_brief("Y1-spring-13")
    check("chat_for_brief 默认只读不吞未读（预算耗尽/超时前保留）",
          len(peek1["unread"]) == 1 and len(peek2["unread"]) == 1 and not peek2["recent_read"],
          f"peek1={peek1} peek2={peek2}")
    mp_test.commit_brief_chat(peek1["unread"], day_stamp="Y1-spring-13")
    after_commit = mp_test.chat_for_brief("Y1-spring-13")
    check("commit_brief_chat 后转入 recent_read，不再重复出现在 unread",
          not after_commit["unread"] and len(after_commit["recent_read"]) == 1,
          f"after={after_commit}")
    check("自动挂机服 !event 广播被识别，不触发打断",
          is_auto_server_broadcast(peek1["unread"][0])
          and not is_auto_server_broadcast("[春13 09:05] 💬 队友对你说：快来帮我浇水"),
          repr(peek1["unread"][0]))

    # MpDirector 遇到挂机服广播不写 pending_user_intent
    g_sync = _get_mp_sync()
    old_meta = dict(g_sync._meta)
    g_sync.reset_daily_chat()
    g_sync._chat_seq = 0
    g_sync.update(mp_meta)
    dummy_ctl = _NS(pending_user_intent=None, llm_raw_fn=None)
    director = MpDirector(_NS(enabled=True, quick_chat_reply=True, max_chat_replies_per_day=10))
    director.observe(dummy_ctl, mp_meta)
    check("挂机服广播不触发 MpDirector pending_user_intent 打断",
          dummy_ctl.pending_user_intent is None and "忽略挂机服广播" in director.last_note,
          f"intent={dummy_ctl.pending_user_intent} note={director.last_note}")
    g_sync._meta = old_meta
    g_sync.reset_daily_chat()

    # 32) 箱子存取：take_items 支持列表参数且能跨图定位装着目标物品的小屋箱子
    class _ChestRest:
        def __init__(self):
            self.loc = "Farm"
            self.pos = (10, 10)
            self.cmds = []

        def state(self):
            return {
                "ready": True,
                "meta": {
                    "game": {"year": 1, "season": "spring", "day": 13, "time": 930,
                             "festival": False,
                             "festival_info": {"name": "彩蛋节", "location": "Town", "start": 900, "end": 1400, "open": True, "active": False}},
                    "player": {"location": self.loc, "tile_x": self.pos[0], "tile_y": self.pos[1]},
                    "chests": [
                        {"map": "Farm", "x": 70, "y": 15, "used": 1, "capacity": 36, "items": ["石头x10"]},
                        {"map": "FarmHouse_me", "x": 4, "y": 6, "used": 2, "capacity": 36, "items": ["防风草种子x7", "木材x40"]},
                    ],
                },
            }

    class _ChestExec:
        def __init__(self, rest):
            self.rest = rest
            self.traveled = []
            self.walked = []

        def _meta(self): return self.rest.state()["meta"]
        def _map(self, m): return m["player"]["location"]
        def _pos(self, m): return (m["player"]["tile_x"], m["player"]["tile_y"])
        def _find_chest(self, _m): return None

        def _travel(self, dest, _res, _prog=None, exact_map=False):
            self.traveled.append((dest, exact_map))
            if dest == "Town":
                # 模拟进入节日地图时游戏把玩家切进 Temp 临时图
                self.rest.loc = "Temp"
                return False
            self.rest.loc = dest
            return True

        def _adjacent_stands(self, _m, tile):
            return [(tile[0], tile[1] + 1)]

        def _walk_to(self, stand, _res, _prog=None):
            self.walked.append(stand)
            self.rest.pos = stand
            return True

        def _command(self, tool, args, timeout=60.0):
            self.rest.cmds.append((tool, args))
            if tool == "take_items":
                return {"ok": True, "result": "从箱子取出：防风草种子x7、木材x40"}
            if tool == "festival":
                return {"ok": True, "result": "进入了彩蛋节。（用 dialogue 不带参数继续/关闭对话）"}
            return {"ok": True, "result": "ok"}

    c_rest = _ChestRest()
    c_exec = _ChestExec(c_rest)
    take_res = run_service("take_items", {"items": ["防风草种子", "木材"]}, c_exec, c_rest, None)
    check("take_items 支持列表参数并跨图去小屋箱子精准取物",
          take_res.ok
          and c_exec.traveled == [("FarmHouse_me", True)]
          and c_exec.walked == [(4, 7)]
          and c_rest.cmds[-1] == ("take_items", {"x": 4, "y": 6, "items": "防风草种子,木材"}),
          f"ok={take_res.ok} msg={take_res.message} traveled={c_exec.traveled} cmds={c_rest.cmds}")

    # 33) 节日入场：先用 MoveDecision 走进举办地图（切进 Temp 也算成功）+ 清洗尾注 + 不假升级
    c_rest.loc = "Farm"
    c_exec.traveled.clear()
    fest_res = run_service("festival_action", {"action": "enter"}, c_exec, c_rest, None)
    check("festival_action(enter) 跨图入场到 Temp 后正常完成且剥离尾注",
          fest_res.ok and (not fest_res.needs_escalation)
          and c_exec.traveled == [("Town", False)]
          and "用 dialogue" not in fest_res.message,
          f"ok={fest_res.ok} esc={fest_res.needs_escalation} traveled={c_exec.traveled} msg={fest_res.message!r}")

    # 34) growth=0 树种子不进 WT trees 候选；Big Chest 进 chests；place_item 与空地砍树触发强制刷新
    seed_world = WorldData()
    seed_world._maps["Farm"] = {
        "width": 80, "height": 65,
        "terrain_features": [
            {"type": "Tree", "x": 50, "y": 26, "growth": 0},
            {"type": "Tree", "x": 55, "y": 30, "growth": 3},
        ],
        "objects": [
            {"name": "Big Chest", "x": 71, "y": 16},
            {"name": "Gift Box", "x": 5, "y": 5},
        ],
    }
    seed_idx = GroundedWorldIndex(seed_world)
    objs = seed_idx._map_objects("Farm")
    check("growth=0 树种子不进 trees，Big Chest 进 chests 且排除 Gift Box",
          objs["trees"] == [{"x": 55, "y": 30}]
          and objs["chests"] == [{"x": 71, "y": 16}],
          f"trees={objs['trees']} chests={objs['chests']}")

    refresh_rest = _ForceRest()
    refresh_world = WorldData()
    refresh_ctl = StardewAgentController(rest=refresh_rest, world=refresh_world, wt_service=None,
                                         executor=None, memory=None, llm_chat_fn=None, config={})
    refresh_ctl.live_context.location = "Farm"
    refresh_world.mark_synced("Farm")
    refresh_ctl._after_action_refresh(ExecResult(ok=True, action="place_item"))
    after_place = refresh_rest.location_calls
    refresh_ctl._after_action_refresh(ExecResult(
        ok=False, action="chop_tree",
        message="失败：(50,26) 现在是空地，没有可作用的树/石头/物体",
    ))
    check("place_item 成功与 chop_tree 撞空地失败均强制刷新当前图",
          after_place == 1 and refresh_rest.location_calls == 2,
          f"after_place={after_place} total={refresh_rest.location_calls}")

    # 35) tidy_backpack capability 可跨图定位箱子执行；LLM 超时清空残余 macro_queue
    c_rest.loc = "Town"
    c_exec.traveled.clear()
    tidy_res = run_service("tidy_backpack", {}, c_exec, c_rest, None)
    check("tidy_backpack capability 跨图走到箱子旁执行",
          tidy_res.ok
          and c_exec.traveled == [("Farm", True)]
          and c_rest.cmds[-1] == ("tidy_backpack", {"x": 70, "y": 15}),
          f"ok={tidy_res.ok} traveled={c_exec.traveled} cmds={c_rest.cmds[-2:]}")

    def _boom_llm(_msgs):
        raise TimeoutError("45s timeout")

    err_ctl = StardewAgentController(rest=_ForceRest(), world=None, wt_service=None,
                                     executor=None, memory=None, llm_chat_fn=_boom_llm, config={})
    err_ctl.live_context.day_stamp = "Y1-spring-15"
    err_ctl.macro_queue = [mk_step("放置宝箱", "chest")]
    err_ctl._request_macro_plan(reason="craft_failed")
    check("主 LLM 超时/异常时清空残余 macro_queue，防止跳步执行",
          not err_ctl.macro_queue and err_ctl.active_step is None,
          f"queue={len(err_ctl.macro_queue)} active={err_ctl.active_step}")

    # 36) 预算耗尽/LLM 失败不吞未读聊天；满箱同类可堆叠放行、无同类直接拒绝不白跑
    old_meta2 = dict(g_sync._meta)
    g_sync.reset_daily_chat()
    chat_line = "[春15 10:00] 💬 队友对你说：等会一起下矿"
    chat_meta = {
        "game": {"year": 1, "season": "spring", "day": 15, "time": 1000},
        "player": {"location": "Farm", "tile_x": 10, "tile_y": 10, "health": 100, "max_health": 100, "energy": 200, "max_energy": 270},
        "inventory": [],
        "multiplayer": {
            "is_host": False, "mode": "hybrid", "home_map": "FarmHouse_me",
            "players": [{"name": "Me", "is_host": False, "is_me": True, "map": "Farm", "pos": [10, 10]}],
            "houses": [], "chat_inbox": {"seq": 9, "unread": [chat_line]},
        },
    }
    g_sync.update(chat_meta)

    class _ChatFailRest:
        def state(self): return {"ready": True, "meta": chat_meta}
        def get(self, *_a, **_k): return {"ok": True}

    cf_ctl = StardewAgentController(rest=_ChatFailRest(), world=None, wt_service=None,
                                    executor=None, memory=None, llm_chat_fn=_boom_llm, config={})
    cf_ctl.live_context.day_stamp = "Y1-spring-15"
    cf_ctl._request_macro_plan()
    still_unread = g_sync.chat_for_brief("Y1-spring-15")["unread"]
    # 换成正常 LLM：成功应用宏计划后才提交为已读
    cf_ctl.llm_chat_fn = lambda _m: '{"mode":"wait","thought":"收到","mood":"平静","plan_steps":[]}'
    cf_ctl._request_macro_plan()
    after_ok_unread = g_sync.chat_for_brief("Y1-spring-15")["unread"]
    check("LLM 超时不吞未读聊天，真正规划成功后才标已读",
          still_unread == [chat_line] and not after_ok_unread,
          f"still={still_unread} after={after_ok_unread}")
    g_sync._meta = old_meta2
    g_sync.reset_daily_chat()

    class _FullChestRest:
        def __init__(self):
            self.loc = "Town"
            self.pos = (5, 5)
            self.cmds = []

        def state(self):
            return {
                "ready": True,
                "meta": {
                    "player": {"location": self.loc, "tile_x": self.pos[0], "tile_y": self.pos[1]},
                    "inventory": [{"name": "木材", "count": 20, "is_tool": False},
                                  {"name": "防风草", "count": 3, "is_tool": False}],
                    "chests": [{"map": "Farm", "x": 70, "y": 15, "used": 36, "capacity": 36,
                                "items": ["木材x50", "石头x20"]}],
                },
            }

    fc_rest = _FullChestRest()
    fc_exec = _ChestExec(fc_rest)
    no_stack = run_service("store_items", {"items": "防风草"}, fc_exec, fc_rest, None)
    check("全满箱且无同类物品时直接拒绝，不白跑跨图",
          (not no_stack.ok) and "都已满" in no_stack.message and not fc_exec.traveled,
          f"ok={no_stack.ok} msg={no_stack.message} traveled={fc_exec.traveled}")
    yes_stack = run_service("store_items", {"items": "木材"}, fc_exec, fc_rest, None)
    check("全满箱但有同类可堆叠物品（木材）允许前去叠加存入",
          yes_stack.ok and fc_exec.traveled == [("Farm", True)]
          and fc_rest.cmds[-1] == ("store_items", {"x": 70, "y": 15, "items": "木材"}),
          f"ok={yes_stack.ok} traveled={fc_exec.traveled} cmds={fc_rest.cmds}")

    # 37) take_items / ship_items / store_items 剥离 x数量 后缀，不再因为 LLM 抄了数量后缀而失败
    c_rest.loc = "Farm"
    c_exec.traveled.clear()
    take_x = run_service("take_items", {"items": ["防风草种子x7", "木材×40"]}, c_exec, c_rest, None)
    check("take_items 剥离 x/× 数量后缀后精准命中箱子并传纯名称给 Mod",
          take_x.ok and c_rest.cmds[-1] == ("take_items", {"x": 4, "y": 6, "items": "防风草种子,木材"}),
          f"ok={take_x.ok} msg={take_x.message} cmd={c_rest.cmds[-1] if c_rest.cmds else None}")

    class _ShipXRest:
        def __init__(self):
            self.cmds = []
        def state(self):
            return {"ready": True, "meta": {"inventory": [
                {"name": "防风草", "count": 11, "is_tool": False},
                {"name": "青豆", "count": 2, "is_tool": False},
            ]}}
    class _ShipXExec:
        def __init__(self, rest): self.rest = rest
        def _ensure_at_shipping_bin(self, _m, _p=None): return True
        def _command(self, tool, args, timeout=60.0):
            self.rest.cmds.append((tool, args))
            return {"ok": True, "result": "ok"}
    sx_rest = _ShipXRest()
    sx_res = run_service("ship_items", {"items": ["防风草x11", "青豆×2"]}, _ShipXExec(sx_rest), sx_rest, None)
    check("ship_items 剥离 x/× 数量后缀后正常出货",
          sx_res.ok and sx_rest.cmds == [("ship_items", {"item": "防风草"}), ("ship_items", {"item": "青豆"})],
          f"ok={sx_res.ok} msg={sx_res.message} cmds={sx_rest.cmds}")

    # 38) rest_client.state() 遇到切图瞬时 HTTP 500 自动重试恢复
    from agent.rest_client import StardewRestClient, StardewRestError
    rc = StardewRestClient()
    rc_calls = {"n": 0}
    def _flaky_get(path, params=None, timeout=None, raise_on_error=True):
        rc_calls["n"] += 1
        if rc_calls["n"] < 2:
            raise StardewRestError("GET /state HTTP 500: Object reference not set")
        return {"ok": True, "ready": True, "meta": {}}
    rc.get = _flaky_get
    st_ok = rc.state()
    check("rest.state() 遇到瞬时 HTTP 500 自动重试成功",
          st_ok.get("ok") is True and rc_calls["n"] == 2,
          f"calls={rc_calls['n']} res={st_ok}")

    # 39) _travel() 与 P0 在矿洞层调用 MineTask._leave() 返回 bool 不再抛异常或误报失败
    from agent.tasks.mine_base import MineTaskBase
    orig_leave = MineTaskBase._leave
    try:
        MineTaskBase._leave = lambda self, res: (setattr(res, "message", "模拟出矿失败"), setattr(res, "ok", False), False)[2]
        class _MineTravelRest:
            def state(self):
                return {"ready": True, "meta": {"player": {"location": "UndergroundMine5", "tile_x": 3, "tile_y": 3}}}
            def get(self, *_a, **_k):
                return {"ok": True}
        class _MineTravelExec(ExecutorBaseMixin):
            def __init__(self):
                super().__init__(_MineTravelRest(), None)
        mt_exec = _MineTravelExec()
        mt_res = ExecResult(mode="test")
        mt_ok = mt_exec._travel("Farm", mt_res, None)
        check("_travel() 矿洞内出矿失败返回 False 且不抛 bool.ok 异常",
              (not mt_ok) and mt_res.needs_escalation and "模拟出矿失败" in mt_res.escalation_reason,
              f"ok={mt_ok} esc={mt_res.escalation_reason!r}")

        # P0 出矿成功时 _survival_notice 不应误报“P0 出矿失败”；出矿失败时保留失败说明
        p0_ctl = StardewAgentController(rest=_MineTravelRest(), world=None, wt_service=None,
                                        executor=mt_exec, memory=None, llm_chat_fn=None, config={})
        p0_ctl.task = SimpleNamespace(in_mine=lambda: True, _leave=lambda res: (setattr(res, "ok", True), True)[1])
        p0_ctl._p0_interrupt("health_critical")
        ok_notice = getattr(p0_ctl, "_survival_notice", "")
        p0_ctl.task = SimpleNamespace(in_mine=lambda: True, _leave=lambda res: (setattr(res, "message", "梯子被堵"), False)[1])
        p0_ctl._p0_interrupt("health_critical")
        fail_notice = getattr(p0_ctl, "_survival_notice", "")
        check("P0 出矿成功不误报失败，失败时保留 P0 出矿失败说明",
              ("P0 出矿失败" not in ok_notice) and ("P0 出矿失败：梯子被堵" in fail_notice),
              f"ok_notice={ok_notice!r} fail_notice={fail_notice!r}")
    finally:
        MineTaskBase._leave = orig_leave

    # 40) route_text 游玩中直达建议与停止（不赌聊天 LLM 调工具），过滤纯夸奖与纯问句，且 8 秒内去重
    import importlib
    sys.path.insert(0, str(PLUGIN.parent))
    plg_mod = importlib.import_module("stardew_embodiment.plugin")
    tool = plg_mod.StardewControlTool()
    plg = plg_mod.PLUGIN
    old_playing = plg.controller.playing
    old_pending = plg.controller.pending_user_intent
    old_stop = plg.stop_playing
    old_log = plg._runtime_log
    old_cancel = plg.controller._cancel_task
    stopped = []
    pushed = []
    try:
        plg.controller.playing = True
        plg.controller.pending_user_intent = None
        plg.controller._cancel_task = lambda: None
        plg._runtime_log = lambda *_a, **_k: None
        plg.stop_playing = lambda: stopped.append(True)
        plg._last_suggestion_ts = 0.0
        plg._last_suggestion_src = ""
        # 正例：实机日志里全部被聊天 LLM 吞掉的真实建议
        must_forward = [
            "出出货，能多挣点钱的",
            "别买种子了啦，钱都亏完了，多出出货，不要石头木头全在箱子里面",
            "你是不是把所有东西锁箱子里了，去看看箱子",
            "别挖矿了",
            "出货知道吗，你知道你现在没钱吗",
            "求你别挖矿了",
            "不是犁地啊，浇水好吗，浇水",
        ]
        # 反例：纯夸奖、纯状态询问与日常自述闲聊，不应打断游戏任务
        must_skip = [
            "厉害厉害，这么强，不愧是喵呜",
            "这么强，喵呜还当上种地小能手了，真厉害，摸摸头",
            "你现在要去干嘛",
            "你在商店干什么",
            "你现在身上多少钱",
            "你能从箱子取货吗",
            "我先回家睡觉了",
            "今天买奶茶花了不少钱",
            "别人说星露谷很好玩",
        ]
        fwd_ok = all(tool._is_gameplay_suggestion(s) for s in must_forward)
        skip_ok = all(not tool._is_gameplay_suggestion(s) for s in must_skip)
        check("route_text 精准识别游玩建议/纠偏并过滤纯夸奖与状态问句",
              fwd_ok and skip_ok,
              f"fwd={[(s, tool._is_gameplay_suggestion(s)) for s in must_forward if not tool._is_gameplay_suggestion(s)]} "
              f"skip={[(s, tool._is_gameplay_suggestion(s)) for s in must_skip if tool._is_gameplay_suggestion(s)]}")
        # route_text 不再把建议直接当命令透传；主 LLM 自己决定
        plg.controller.pending_user_intent = None
        tool.route_text("别挖矿了，去出货")
        route_intent = plg.controller.pending_user_intent
        check("route_text 建议交主 LLM 决策，不再自动透传",
              route_intent is None,
              f"intent={route_intent!r}")
        plg.push_user_suggestion("别挖矿了，去出货", source="tool")
        check("显式 tool suggest 仍可透传",
              plg.controller.pending_user_intent == "别挖矿了，去出货",
              f"intent={plg.controller.pending_user_intent!r}")
        # 停止指令（含“不要玩星露谷”）
        tool.route_text("你先停下，别玩星露谷了，要毁档了")
        tool.route_text("不要玩星露谷了")
        check("route_text 收到明确停止玩星露谷立刻触发 stop_playing",
              len(stopped) == 2,
              f"stopped={stopped}")
    finally:
        plg.controller.playing = old_playing
        plg.controller.pending_user_intent = old_pending
        plg.stop_playing = old_stop
        plg._runtime_log = old_log
        plg.controller._cancel_task = old_cancel

    # 41) MineTask 收尾出矿失败时保留 ok=False 与失败原因，不再伪报 ok=True
    from agent.tasks.mine_base import MineTaskBase
    orig_leave2 = MineTaskBase._leave
    try:
        MineTaskBase._leave = lambda self, res: (setattr(res, "message", "出口梯子被怪挡住"), setattr(res, "ok", False), False)[2]
        mt_leave_fail = MineTask(executor=mt_exec, world=None, rest=_MineTravelRest(), target_floor=5, game_hours=1.0)
        mt_leave_fail.started_clock = 900
        res_leave_fail = mt_leave_fail.step()
        check("MineTask 达标收尾但出矿失败时上报 ok=False 且带失败原因",
              mt_leave_fail.done
              and (not res_leave_fail.ok)
              and res_leave_fail.needs_escalation
              and "出口梯子被怪挡住" in res_leave_fail.escalation_reason,
              f"ok={res_leave_fail.ok} esc={res_leave_fail.needs_escalation} reason={res_leave_fail.escalation_reason!r}")

        MineTaskBase._leave = lambda self, res: (setattr(res, "ok", True), True)[1]
        mt_leave_ok = MineTask(executor=mt_exec, world=None, rest=_MineTravelRest(), target_floor=5, game_hours=1.0)
        mt_leave_ok.started_clock = 900
        res_leave_ok = mt_leave_ok.step()
        check("MineTask 达标收尾且出矿成功时上报 ok=True",
              mt_leave_ok.done and res_leave_ok.ok and "已离开矿洞" in res_leave_ok.message,
              f"ok={res_leave_ok.ok} msg={res_leave_ok.message!r}")
    finally:
        MineTaskBase._leave = orig_leave2

    passed = sum(1 for r in results if r)
    print(f"\n结果：{passed}/{len(results)} 通过")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
