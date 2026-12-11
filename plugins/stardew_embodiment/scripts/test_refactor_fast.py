# -*- coding: utf-8 -*-
"""重构后的快速离线验收（不需要开游戏/不需要 API）。

覆盖：
1. 主 LLM 宏步骤 = WT 训练输入同构（无 arrive_primitive/工具名）
2. 游戏刻/现实时间换算
3. 四层记忆：当天流水 / 日记 / 重要摘要 / 记事本
4. 真实农场候选地块 + 作物目录
5. MineTask：进/下梯/敲石不走 explore_mine 长循环
6. FarmTask：按 LLM 给的矩形分批 clear→till→plant
7. 界面：不同对话内容 → 不同 choice；无选项剧情批量合并

运行：
    D:\\.Meowlisis\\runtime\\311\\python.exe plugins\\stardew_embodiment\\scripts\\test_refactor_fast.py
"""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

PLUGIN = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN))

from agent.agent_controller import StardewAgentController  # noqa: E402
from agent.config import StardewConfig  # noqa: E402
from agent.executor_v2 import ExecResult  # noqa: E402
from agent.farm_task import FarmTask  # noqa: E402
from agent.game_clock import feasible_window, format_clock, minutes_left_today, parse_clock  # noqa: E402
from agent.memory_manager import PluginMemoryManager  # noqa: E402
from agent.social.mp_sync import MultiplayerSync  # noqa: E402
from agent.mine_task import MineTask  # noqa: E402
from agent.schemas_v2 import MacroPlanStep, MacroPlanResponse, TargetHint, WTOutputV2, DestinationSpec, ArrivalActionSpec  # noqa: E402
from agent.world_data import WorldData  # noqa: E402

RESULTS = []


def check(name: str, cond: bool, detail: str = "") -> bool:
    RESULTS.append((name, bool(cond), detail))
    print(f"[{'PASS' if cond else 'FAIL'}] {name}" + (f"（{detail}）" if detail else ""))
    return bool(cond)


# ---------------- 1. 契约 ----------------
def test_contract() -> bool:
    step = MacroPlanStep(
        step_id="s1", intent_text="去农场水边钓鱼", goal_type="location_activity",
        target_hint=TargetHint(kind="water_shore"), params={"window": {"end": "17:00"}},
    )
    d = step.to_dict()
    ok = check("宏步骤只含 WT 训练字段", set(d.keys()) == {
        "step_id", "intent_text", "goal_type", "target_hint", "priority", "stop_condition", "status"}, str(d))
    ok &= check("params 不喂给 WT", "params" not in d)
    raw = json.dumps({
        "mode": "macro_plan", "thought": "去钓鱼", "mood": "平静",
        "plan_steps": [{"step_id": "s1", "intent_text": "去农场水边钓鱼", "goal_type": "location_activity",
                        "target_hint": {"kind": "water_shore", "name": None, "location_hint": "unknown"},
                        "priority": 1, "stop_condition": "by 16:00"}],
    }, ensure_ascii=False)
    from agent.schemas_v2 import parse_strict_macro_response
    resp, errors = parse_strict_macro_response(raw)
    ok &= check("主 LLM JSON 不再要求 arrive_primitive", resp is not None and not errors, str(errors))
    return ok


# ---------------- 2. 游戏刻 ----------------
def test_clock() -> bool:
    ok = check("740 -> 07:40", format_clock(740) == "07:40", format_clock(740))
    ok &= check("字符串 7:40 解析", parse_clock("7:40") == 740)
    ok &= check("剩余分钟", minutes_left_today(740) == 980, str(minutes_left_today(740)))
    feasible, est = feasible_window(900, 1700, travel_tiles=20, action_seconds=30)
    ok &= check("可行性预检能算", feasible and est > 0, f"{feasible}/{est:.1f}")
    return ok


# ---------------- 3. 记忆 ----------------
def test_memory() -> bool:
    mem = PluginMemoryManager(tempfile.mkdtemp(prefix="stardew_mem_"))
    mem.set_save_scope("TestSave")
    ok = check("按存档建目录", "saves" in str(mem.root) and "TestSave" in str(mem.root), str(mem.root))
    mem.start_day("Y1-Winter-10", "07:40", "Farm")
    mem.add_event("npc", "和潘妮聊天，好感 +2", importance=3, clock="10:00", location="Town")
    ok &= check("当天流水写入", len(mem.today_events()) >= 2)
    out = mem.write_night_summary("Y1-Winter-10", "snow", "Farm", "23:50", lambda msgs: json.dumps({
        "diary": "今天和潘妮聊了天。",
        "memory": [{"content": "潘妮好感提升", "category": "npc"}],
    }, ensure_ascii=False))
    ok &= check("睡前日记写入", bool(out.get("diary")) and bool(mem.diaries))
    ok &= check("日记按日期落单文件", mem._diary_path("Y1-Winter-10").is_file())
    ok &= check("重要摘要可召回", any("潘妮" in m["content"] for m in mem.active_summaries()))
    ok &= check("日记幂等戳落盘", "Y1-Winter-10" in mem.diary_written_days)
    mem.add_night_report("Y1-Winter-10", "夜里出货结算：木材 120g；钓鱼升到 4 级")
    night_prompt = mem.build_night_prompt("Y1-Winter-10", "snow", "Farm", "23:50")
    ok &= check("夜间结算进入日记 prompt", "夜里出货" in str(night_prompt[-1]["content"]))
    mem.add_short_term("昨天的临时错误")
    mem.start_day("Y1-Winter-11", "07:40", "Farm")
    ok &= check("短期记忆按天清掉", not mem.short_term, str(mem.short_term))
    mem.set_save_scope("OtherSave")
    ok &= check("切换存档后日记隔离", not mem.diaries, f"diaries={len(mem.diaries)}")
    return ok


# ---------------- 4. 农场数据 ----------------
def test_farm_data() -> bool:
    world = WorldData().load()
    plots = world.farm_plots("Farm")
    ok = check("真实候选地块", len(plots) >= 4, str([(p["plot_id"], p["width"], p["height"]) for p in plots[:4]]))
    ok &= check("有 10x10 大块可选", any(p["width"] >= 10 and p["height"] >= 10 for p in plots))
    cat = world.crop_catalog()
    ok &= check("作物目录", len(cat) >= 40 and any(v["seasons"] for v in cat.values()), str(len(cat)))
    return ok


# ---------------- 5. MineTask ----------------
class FakeRest:
    def __init__(self):
        self.map = "UndergroundMine5"
        self.pos = [5, 6]
        self.clock = 600
        self.commands = []
        self.maps = {}

    def _map(self, name, ladder=None, stone=None):
        idx = [[-1] * 10 for _ in range(10)]
        if ladder:
            idx[ladder[1]][ladder[0]] = 173
        return {"name": name, "map": {"layers": [{"tile_index": idx}]},
                "objects": ([{"x": stone[0], "y": stone[1], "name": "Stone"}] if stone else []),
                "player": {"x": self.pos[0], "y": self.pos[1]}}

    def state(self):
        return {"meta": {"player": {"location": self.map, "tile_x": self.pos[0], "tile_y": self.pos[1],
                                    "energy": 200, "health": 100, "max_health": 100,
                                    "inventory_slots": 36, "used_slots": 2, "inventory": []},
                         "game": {"time": self.clock}, "npcs": [], "inventory": []}}

    def location(self, name):
        return self.maps.get(name, self._map(name))

    def command(self, tool, args, timeout=60.0, **kw):
        self.commands.append((tool, args))
        if tool == "interact" and self.map.startswith("UndergroundMine"):
            self.map = "UndergroundMine6"
            self.pos = [4, 5]
            return {"ok": True, "result": "下到第 6 层"}
        if tool == "use_tool":
            return {"ok": True, "result": "敲碎石头"}
        return {"ok": True, "result": ""}


class FakeExec:
    move_v3 = None

    def __init__(self, rest):
        self.rest = rest

    def _adjacent_stand(self, map_name, tile):
        x, y = tile
        for dx, dy in ((0, 1), (-1, 0), (1, 0), (0, -1)):
            nx, ny = x + dx, y + dy
            if 0 <= nx < 10 and 0 <= ny < 10:
                return (nx, ny)
        return None

    def _walk_to(self, tile, result, progress=None):
        self.rest.pos = [tile[0], tile[1]]
        return True

    def _travel(self, dest, result, progress=None):
        self.rest.map = dest
        return True

    def _ensure_at_mine_entrance(self, result, progress=None, start_level=None):
        return True

    def _command(self, tool, args, timeout=180.0, **kw):
        return self.rest.command(tool, args, timeout)

    def _pickup_debris(self, radius=8, progress=None):
        return 0


def test_mine_task() -> bool:
    rest = FakeRest()
    rest.maps["UndergroundMine5"] = rest._map("UndergroundMine5", ladder=(5, 5))
    task = MineTask(executor=FakeExec(rest), world=None, rest=rest, target_floor=0, game_hours=3)
    out = task.step()
    ok = check("MineTask 用 interact 下梯", out.ok and any(c[0] == "interact" for c in rest.commands), str(rest.commands))
    ok &= check("MineTask 不调用 explore_mine", not any(c[0] == "explore_mine" for c in rest.commands))
    ok &= check("层数 +1", task.floors_done == 1, str(task.brief()))
    return ok


# ---------------- 6. FarmTask ----------------
class FarmWorld:
    def farm_plots(self, name="Farm"):
        return [{"plot_id": "P1", "x": 10, "y": 10, "width": 10, "height": 10, "area": 100}]


class FarmRest:
    def __init__(self):
        self.farm = {"debris": 20, "empty_dirt": 0, "thirsty": 5, "ready": 3}
        self.commands = []

    def state(self):
        return {"meta": {"farm": dict(self.farm)}}

    def command(self, tool, args, timeout=60.0, **kw):
        self.commands.append((tool, args))
        if tool == "clear_area":
            self.farm["debris"] = max(0, self.farm["debris"] - 5)
        elif tool == "till_area":
            self.farm["empty_dirt"] += 5
        elif tool == "plant_seeds":
            self.farm["empty_dirt"] = max(0, self.farm["empty_dirt"] - 5)
        return {"ok": True, "result": "ok"}


class FarmExec:
    def __init__(self, rest):
        self.rest = rest

    def _command(self, tool, args, timeout=180.0, **kw):
        return self.rest.command(tool, args, timeout)

    def _pickup_debris(self, radius=8, progress=None):
        return 0


def test_farm_task() -> bool:
    rest = FarmRest()
    task = FarmTask(executor=FarmExec(rest), world=FarmWorld(), rest=rest,
                    plan={"plot_id": "P1", "width": 5, "height": 6, "seed": "Parsnip Seeds",
                          "ops": ["clear", "till", "plant"]})
    for _ in range(5):
        if task.done:
            break
        task.step()
    ok = check("FarmTask 按 5x6 矩形执行", [c[0] for c in rest.commands] == ["clear_area", "till_area", "plant_seeds"],
               str([c[0] for c in rest.commands]))
    ok &= check("FarmTask 矩形边缘正确", all(c[1].get("x2") == 14 and c[1].get("y2") == 15 for c in rest.commands))
    ok &= check("FarmTask 不用固定 10x10", all(c[1].get("x2", 0) - c[1].get("x1", 0) == 4 for c in rest.commands))

    # 默认 ops 包含 water；雨天/无需浇水（thirsty=0）时直接跳过不判失败
    rain_rest = FarmRest()
    rain_rest.farm = {"debris": 20, "empty_dirt": 0, "thirsty": 0, "ready": 0}
    rain_task = FarmTask(executor=FarmExec(rain_rest), world=FarmWorld(), rest=rain_rest,
                         plan={"plot_id": "P1", "width": 4, "height": 4, "seed": "Parsnip Seeds"})
    steps_ok = True
    for _ in range(8):
        if rain_task.done:
            break
        r = rain_task.step()
        steps_ok &= bool(r.ok)
    ok &= check("FarmTask 雨天 thirsty=0 时默认流程跳过浇水且不失败",
                rain_task.done and steps_ok and "所有农活步骤已执行" in rain_task.stop_reason
                and [c[0] for c in rain_rest.commands] == ["clear_area", "till_area", "plant_seeds"],
                f"done={rain_task.done} stop={rain_task.stop_reason} cmds={[c[0] for c in rain_rest.commands]}")
    return ok


# ---------------- 7. UI ----------------
class UiRest:
    def __init__(self):
        self.commands = []
        self.menu = {"type": "Dialogue", "menu_seq": 1, "text": "要买点什么？",
                     "options": ["买种子", "只是路过"],
                     "option_details": [{"index": 0, "text": "买种子"}, {"index": 1, "text": "只是路过"}],
                     "is_question": True, "elements": []}

    def state(self):
        return {"meta": {"game": {"year": 1, "season": "winter", "day": 10, "time": 900},
                         "player": {"location": "SeedShop", "tile_x": 2, "tile_y": 2, "energy": 200,
                                    "money": 500, "inventory_slots": 36, "used_slots": 3},
                         "inventory": [], "farm": {}, "npcs": [], "pets": [], "menu": self.menu}}

    def command(self, tool, args, timeout=60.0, **kw):
        self.commands.append((tool, args))
        return {"ok": True, "result": "ok"}


def test_ui() -> bool:
    rest = UiRest()

    def chat(_messages):
        return json.dumps({"thought": "选只是路过", "actions": [{"cmd": "dialogue", "args": {"choice": 1}}]},
                          ensure_ascii=False)

    ctl = StardewAgentController(rest=rest, world=None, wt_service=None, executor=None,
                                 memory=PluginMemoryManager(tempfile.mkdtemp(prefix="stardew_ui_")),
                                 llm_chat_fn=chat)
    out = ctl._handle_ui(rest.menu, rest.state()["meta"])
    ok = check("界面按内容选 choice=1", rest.commands and rest.commands[0] == ("dialogue", {"choice": 1}), str(rest.commands))
    ok &= check("界面决策返回 actions", bool(out.get("actions")))
    return ok


def test_wt_autostart_config() -> bool:
    cfg = StardewConfig.from_dict({
        "model": {"wt_auto_start": False, "wt_launch_command": "llama-server --port 8089",
                  "wt_start_timeout_sec": 30},
    })
    ok = check("WT 自动启动配置可关闭", cfg.wt_auto_start is False)
    ok &= check("WT 自定义启动命令读取", cfg.wt_launch_command == "llama-server --port 8089")
    ok &= check("WT 启动超时读取", abs(cfg.wt_start_timeout_sec - 30) < 1e-6)
    return ok


def test_mp_self_filter() -> bool:
    mp = MultiplayerSync()
    mp._meta = {"players": [
        {"name": "Me", "is_me": True, "map": "Farm"},
        {"name": "Friend", "is_me": False, "map": "Town"},
        {"name": "Host", "is_me": False, "is_host": True, "map": "FarmHouse"},
    ]}
    others = [p["name"] for p in mp.other_players()]
    me = (mp.me() or {}).get("name")
    ok = check("联机排除玩家自己", others == ["Friend", "Host"], str(others))
    ok &= check("联机 me 仍是自己", me == "Me", str(me))
    return ok


def test_mp_sync_targets() -> bool:
    mp = MultiplayerSync()
    mp._meta = {"houses": [
        {"id": "host_house", "map": "FarmHouse"},
        {"id": "cabin_1", "map": "FarmHousea091e108", "owner": "Other"},
        {"id": "cabin_2", "map": "FarmHouseb2e8501d", "owner": "Me", "is_mine": True},
    ]}
    names = mp._sync_targets(None, "FarmHouseb2e8501d")
    ok = check("热同步不再全量扫小屋", names == ["Farm", "FarmHouseb2e8501d", "FarmHouse"],
               str(names))
    return ok


def main() -> int:
    tests = [("契约", test_contract), ("游戏刻", test_clock), ("记忆", test_memory),
             ("农场数据", test_farm_data), ("MineTask", test_mine_task),
             ("FarmTask", test_farm_task), ("界面", test_ui),
             ("WT 自动启动配置", test_wt_autostart_config), ("联机排除自己", test_mp_self_filter),
             ("联机热同步瘦身", test_mp_sync_targets)]
    for name, fn in tests:
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            check(f"{name} 未抛异常", False, f"{type(exc).__name__}: {exc}")
    failed = [r for r in RESULTS if not r[1]]
    print(f"\n结果：{len(RESULTS) - len(failed)}/{len(RESULTS)} 通过")
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
