# -*- coding: utf-8 -*-
"""星露谷数字人插件：不依赖真游戏的核心契约自检。

覆盖：
1. 主程序 PluginLoader 能加载，且 interface_tools 契约成立
2. 真实导出地图的碰撞/交互格正确载入
3. WorldGraph 只从真实 warps/门/建筑构建
4. MoveDecision A* 在真实地图上可规划，未授权不穿墙、授权才破障
5. WorldTranslator 只用真实物体 ID，可达性固定 unknown
6. 未连接时 LiveContextSnapshot 不编造进度
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = ROOT / "plugins" / "stardew_embodiment"
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(PLUGIN_DIR))
os.chdir(ROOT)

from func.toolbox.plugins.loader import PluginLoader  # noqa: E402
from agent.game_bridge import SMAPIEventBridge  # noqa: E402
from agent.map_manager import EntityManager, MapManager  # noqa: E402
from agent.move_decision_service import MoveDecisionService  # noqa: E402
from agent.schemas import LiveContextSnapshot, WorldObject  # noqa: E402
from agent.world_graph import WorldGraph  # noqa: E402
from agent.world_translator_service import WorldTranslatorService  # noqa: E402


def check(name: str, cond: bool, detail: str = "") -> bool:
    print(f"[{'PASS' if cond else 'FAIL'}] {name}" + (f"（{detail}）" if detail else ""))
    return cond


def main() -> int:
    ok = True
    real_dir = PLUGIN_DIR / "datasets" / "real_world"
    farmhouse = real_dir / "maps" / "FarmHouse.json"

    # 1) 主程序加载契约
    plugin = PluginLoader(str(ROOT / "plugins")).load("stardew_embodiment")
    ok &= check("插件可被主程序加载", plugin is not None and plugin.id == "stardew_embodiment")
    ok &= check("interface_tools 契约成立", hasattr(plugin, "interface_tools") and plugin.interface_tools() == [])
    ok &= check("未游玩时 prompt_hint 不泄露游戏进度", "矿洞" not in plugin.prompt_hint())

    # 2) 真实地图碰撞
    mgr = MapManager()
    mgr.export_root = real_dir
    loaded = mgr.ensure_map("FarmHouse")
    ok &= check("真实地图载入", loaded and (mgr.width, mgr.height) == (12, 12), f"{mgr.width}x{mgr.height}")
    ok &= check("逐格碰撞与游戏导出一致", mgr.tiles[8][9].collision is True and mgr.tiles[9][8].collision is False)

    # 3) WorldGraph 真实拓扑
    wg = WorldGraph(data_dir=real_dir)
    route = wg.build_travel_plan("Forest", "SeedShop")
    ok &= check(
        "WorldGraph 使用真实 warps/门",
        route is not None and [e.to_map for e in route.legs][:2] == ["Town", "SeedShop"],
        str([e.to_map for e in route.legs]) if route else "None",
    )

    # 4) MoveDecision A*
    svc = MoveDecisionService(mgr, EntityManager(mgr))
    path = svc.plan_astar((8, 9), (5, 8), need_adjacent=False, allow_destroy=False, max_break_cost=0)
    ok &= check("真实地图 A* 可规划", bool(path) and path[0] == (8, 9), f"{len(path) if path else 0} steps")

    wall = MapManager(width=5, height=5)
    for y in range(5):
        wall.tiles[y][2].collision = True
        wall.tiles[y][2].passable = "blocked"
        wall.tiles[y][2].destructible = y == 2
        wall.tiles[y][2].break_cost = 1
    svc2 = MoveDecisionService(wall, EntityManager(wall))
    denied = svc2.plan_astar((1, 2), (4, 2), need_adjacent=False, allow_destroy=False, max_break_cost=1)
    allowed = svc2.plan_astar((1, 2), (4, 2), need_adjacent=False, allow_destroy=True, max_break_cost=1)
    ok &= check("未授权不破障", denied is None)
    ok &= check("授权后才破障", allowed is not None and (2, 2) in allowed)

    # 5) WorldTranslator 只用真实 ID
    wt_mgr = MapManager()
    wt_mgr.map_name = "Farm"
    wt_mgr.player_pos = (1, 1)
    wt_mgr.upsert_object(
        WorldObject(id="tree:2:1", type="tree", name="树", position=(2, 1), state="mature",
                    interactable=True, passable=False, destructible=True, break_cost=3)
    )
    wt = WorldTranslatorService()
    out, audit = wt.translate(wt_mgr, EntityManager(wt_mgr), goal="collect_wood")
    ok &= check("WorldTranslator 校验通过", audit.valid, str(audit.errors[:2]))
    ok &= check(
        "输出全部来自真实 ID",
        all(item.get("id") == "tree:2:1" for item in out.relevant_objects),
        str(out.relevant_objects),
    )
    ok &= check(
        "可达性固定 unknown",
        out.environment_summary.get("target_accessibility") == "unknown",
    )

    # 6) 未连接不编造
    snap = LiveContextSnapshot()
    hint = snap.render_prompt_hint(mode="background")
    ok &= check("未连接快照为中性", "未连接" in hint and "矿洞" not in hint, hint[:80])

    # 7) bridge 结构
    bridge = SMAPIEventBridge()
    ok &= check("bridge 使用 8766 REST", "8766" in bridge.base_url and hasattr(bridge, "step"))

    print("\n结果:", "全部通过" if ok else "有失败项")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
