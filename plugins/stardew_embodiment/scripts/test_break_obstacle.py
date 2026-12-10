# -*- coding: utf-8 -*-
"""软障碍测试：模型是否真的会选 BREAK 破障并把它清掉。

流程：在真实地图上找一块可破坏障碍（石头/杂草/树枝），把「它本身」设为目标，
允许破障（allow_destroy=True, budget=5），看：
 1) 模型是否输出 BREAK（执行器会调 use_tool）
 2) 障碍是否真的被清除（重新拉实时地图确认 destructible 变 False）

    python scripts/test_break_obstacle.py
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

PLUGIN = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN))

from agent.rest_client import StardewRestClient, StardewRestError  # noqa: E402
from agent.world_data import WorldData  # noqa: E402
from agent.move_decision_v3 import MoveDecisionV3Service, MoveDecisionRunnerV3  # noqa: E402

SAVE = "Test_453649310"


def where(rest):
    pl = (rest.state().get("meta") or {}).get("player") or {}
    return str(pl.get("location") or ""), (int(pl.get("tile_x") or 0), int(pl.get("tile_y") or 0))


def ensure_ready(rest):
    for _ in range(40):
        try:
            if rest.state().get("ready"):
                return True
        except StardewRestError:
            pass
        time.sleep(1.0)
    return False


def ensure_free(rest):
    for _ in range(4):
        m = (rest.state().get("meta") or {}).get("menu") or {}
        if not m.get("type"):
            return
        try:
            ack = rest.command("close_menu", {}, timeout=60.0)
        except StardewRestError:
            return
        if "skip_event" in str(ack.get("result") or ""):
            try:
                rest.command("skip_event", {}, timeout=120.0)
            except StardewRestError:
                pass
        time.sleep(0.5)


def destructible_at(map_obj, x, y) -> bool:
    return bool(map_obj.destructible[y, x])


def main() -> int:
    rest = StardewRestClient()
    if not rest.ping().get("save"):
        rest.load(SAVE)
        if not ensure_ready(rest):
            print("[break] 读档超时")
            return 2
    ensure_free(rest)
    world = WorldData().load()
    svc = MoveDecisionV3Service(world, str(PLUGIN / "checkpoints" / "movedecision_v3" / "movedecision_2d.onnx"))
    runner = MoveDecisionRunnerV3(rest, world, svc)

    loc, pos = where(rest)
    if loc != "Farm":
        try:
            rest.command("travel_to", {"location": "Farm", "detour": True}, timeout=300.0)
        except StardewRestError:
            pass
        time.sleep(1.5)
        ensure_free(rest)
        loc, pos = where(rest)
    map_obj = svc.load_map(rest.location(loc), loc)
    print(f"[break] {loc} 起点 {pos}")

    # 找玩家可达的障碍：石头(一镐就碎)优先，其次树枝/杂草，最后树
    def kind_rank(map_obj, x, y) -> int:
        name = ""
        payload = getattr(map_obj, "source_payload", {}) or {}
        loc_data = payload.get("location") if isinstance(payload.get("location"), dict) else payload
        for obj in (loc_data.get("objects") or []):
            try:
                if int(obj.get("x")) == x and int(obj.get("y")) == y:
                    name = str(obj.get("name") or "").lower()
                    break
            except (TypeError, ValueError):
                continue
        if "stone" in name or "石" in name:
            return 0
        if "twig" in name or "枝" in name:
            return 1
        if "weed" in name or "grass" in name or "草" in name:
            return 2
        return 3

    cands = []
    for y in range(map_obj.height):
        for x in range(map_obj.width):
            if not destructible_at(map_obj, x, y):
                continue
            m = abs(x - pos[0]) + abs(y - pos[1])
            if m < 2 or m > 25:
                continue
            cands.append((kind_rank(map_obj, x, y), m, x, y))
    cands.sort()
    print(f"[break] 候选障碍 {len(cands)} 个，先试：{cands[:3]}")

    for rank, m, x, y in cands[:10]:
        if svc.plan_astar(map_obj, pos, (x, y), allow_destroy=True, max_break_cost=5) is None:
            continue
        tool = MoveDecisionV3Service.tool_for_tile(map_obj, x, y)
        print(f"\n[break] 目标障碍 ({x},{y}) 距离{m} 工具={tool}")
        before = svc.load_map(rest.location(loc), loc)
        was = destructible_at(before, x, y)
        res = runner.walk(map_obj, (x, y), goal=(x, y), allow_destroy=True, max_break_cost=5)
        print(f"[break] walk -> ok={res.get('ok')} reason={res.get('reason')} steps={res.get('steps')} "
              f"model_steps={res.get('model_steps')}")
        time.sleep(0.6)
        after_map = svc.load_map(rest.location(loc), loc)
        now = destructible_at(after_map, x, y) if after_map else None
        cleared = was and now is False
        print(f"[break] 障碍 ({x},{y})：破坏前 destructible={was} 破坏后={now} → {'已清除 ✓' if cleared else '仍在 ✗'}")
        if cleared:
            print("\n[break] PASS：模型选择了破障并把障碍清掉")
            return 0
    print("\n[break] FAIL：没能在真实地图上完成一次破障")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
