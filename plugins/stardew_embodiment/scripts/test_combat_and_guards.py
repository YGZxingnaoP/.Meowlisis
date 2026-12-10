# -*- coding: utf-8 -*-
"""回归测试：战斗贴近/矿洞自卫/停止信号/越界容错/商店前缀归一化/关门预检。

不依赖游戏实例：全部用假 executor/rest/world 验证控制层与接地层的纯逻辑。
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

PLUGIN = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN))

from agent.control.controller import StardewAgentController  # noqa: E402
from agent.execution.exec_base import ExecutorBaseMixin  # noqa: E402
from agent.execution.exec_primitives import ExecutorPrimitivesMixin  # noqa: E402
from agent.execution.services import run_service  # noqa: E402
from agent.grounding.wt_service import WorldTranslatorV3Service  # noqa: E402
from agent.schemas_v2 import (  # noqa: E402
    ArrivalActionSpec,
    DestinationSpec,
    MacroPlanStep,
    TargetHint,
    WTOutputV2,
)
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

    passed = sum(1 for r in results if r)
    print(f"\n结果：{passed}/{len(results)} 通过")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
