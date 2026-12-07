# -*- coding: utf-8 -*-
"""真机场景验收：①去河边钓鱼点 ②下矿并挖掉一块石头。全部用 MD v3 逐格移动。

    python scripts/test_fishing_and_mine.py --scenario fishing
    python scripts/test_fishing_and_mine.py --scenario mine
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agent.move_decision_v3 import MoveDecisionRunnerV3, MoveDecisionV3Service  # noqa: E402
from agent.rest_client import StardewRestClient, StardewRestError  # noqa: E402
from agent.world_data import WorldData  # noqa: E402


def where(rest):
    pl = (rest.state().get("meta") or {}).get("player") or {}
    return str(pl.get("location") or ""), (int(pl.get("tile_x") or 0), int(pl.get("tile_y") or 0))


def game_clock(rest):
    g = (rest.state().get("meta") or {}).get("game") or {}
    return f"{g.get('season')} {g.get('day')} {g.get('time')}"


def ensure_free(rest) -> bool:
    """把游戏恢复到可移动状态：关界面 / 跳过剧情事件。"""
    for _ in range(5):
        m = (rest.state().get("meta") or {}).get("menu") or {}
        kind = str(m.get("type") or "")
        if not kind:
            return True
        try:
            ack = rest.command("close_menu", {}, timeout=60.0)
        except StardewRestError:
            ack = {}
        text = str(ack.get("result") or "")
        print(f"[free] 关闭 {kind}: {text[:90]}")
        if "skip_event" in text:
            try:
                eack = rest.command("skip_event", {}, timeout=120.0)
                print(f"[free] skip_event: {str(eack.get('result'))[:90]}")
            except StardewRestError as exc:
                print(f"[free] skip_event error: {exc}")
        time.sleep(1.0)
    m = (rest.state().get("meta") or {}).get("menu") or {}
    return not m.get("type")


def do_fishing(rest, world, svc, runner) -> int:
    maps = [m for m in world.fishing_maps() if world.fishing_spots(m)]
    for map_name in maps:
        loc, pos = where(rest)
        if loc != map_name:
            try:
                rest.command("travel_to", {"location": map_name, "detour": True}, timeout=300.0)
            except StardewRestError:
                continue
            time.sleep(1.2)
        loc, pos = where(rest)
        if loc != map_name:
            print(f"[fish] 去 {map_name} 失败，换下一个")
            continue
        live = rest.location(map_name)
        m = svc.load_map(live, map_name)
        if m is None:
            continue
        # Mod 的 BestCast 已经算好了「站位 + 朝向 + 距离」，直接走 stand 格
        best = None
        for spot in world.fishing_spots(map_name):
            stand = spot.get("stand") or []
            if len(stand) != 2:
                continue
            tx, ty = int(stand[0]), int(stand[1])
            if not (0 <= tx < m.width and 0 <= ty < m.height) or not m.passable[ty, tx]:
                continue
            p = svc.plan_astar(m, pos, (tx, ty))
            if p:
                best = ((tx, ty), len(p) - 1, spot)
                break
        if not best:
            print(f"[fish] {map_name} 没有可达的岸边格，换下一个")
            continue
        target, dist, spot = best
        print(f"[fish] {map_name} 站位 {target}（朝向 dir={spot.get('dir')} 距离 {spot.get('distance')}，"
              f"A*={dist} 格），当前 {pos}")
        res = runner.walk(m, target, goal=target)
        loc2, pos2 = where(rest)
        print(f"[fish] walk ok={res.get('ok')} fallback={res.get('fallback')} steps={res.get('steps')} "
              f"model_steps={res.get('model_steps')} -> {pos2} {'到达岸边 ✓' if pos2 == target else 'MISS'}")
        # 到岸边后抛竿（验证站位选对了：Mod 自己能抛出去）
        try:
            fack = rest.command("fish", {}, timeout=300.0)
            print(f"[fish] cast ok={fack.get('ok')} result={str(fack.get('result'))[:130]}")
        except StardewRestError as exc:
            print(f"[fish] cast error: {exc}")
        return 0 if pos2 == target else 1
    return 1


def do_mine(rest, world, svc, runner) -> int:
    loc, pos = where(rest)
    print(f"[mine] 当前 {loc} {pos}，先到矿井口")
    try:
        ack = rest.command("travel_to", {"location": "Mine", "detour": True}, timeout=600.0)
        print(f"[mine] travel_to Mine ok={ack.get('ok')} {str(ack.get('result'))[:100]}")
    except StardewRestError as exc:
        print(f"[mine] travel error: {exc}")
        return 1
    time.sleep(2.0)
    ensure_free(rest)
    loc, pos = where(rest)
    print(f"[mine] 位于 {loc} {pos}")
    if not loc.lower().startswith(("mine", "underground")):
        print("[mine] 没到矿洞")
        return 1
    live = rest.location(loc)
    m = svc.load_map(live, loc)
    if m is None:
        return 1
    # 找一块相邻可挖的石头/矿石
    target = None
    stand = None
    for y in range(max(0, pos[1] - 12), min(m.height, pos[1] + 13)):
        for x in range(max(0, pos[0] - 12), min(m.width, pos[0] + 13)):
            if not m.destructible[y, x]:
                continue
            for dx, dy in ((0, 1), (0, -1), (1, 0), (-1, 0)):
                sx, sy = x + dx, y + dy
                if not (0 <= sx < m.width and 0 <= sy < m.height):
                    continue
                if m.passable[sy, sx] and svc.plan_astar(m, pos, (sx, sy), allow_destroy=True, max_break_cost=5):
                    target = (x, y)
                    stand = (sx, sy)
                    break
            if target:
                break
        if target:
            break
    if not target:
        print("[mine] 附近没有可挖目标")
        return 1
    print(f"[mine] 石头 {target}，先走到相邻格 {stand}")
    res = runner.walk(m, stand, goal=stand, allow_destroy=True, max_break_cost=5)
    loc2, pos2 = where(rest)
    print(f"[mine] walk ok={res.get('ok')} fallback={res.get('fallback')} steps={res.get('steps')} "
          f"model_steps={res.get('model_steps')} -> {pos2}")
    # 用真实工具挖掉它
    try:
        ack = rest.command("use_tool", {"tool": "pickaxe", "x": target[0], "y": target[1], "times": 3}, timeout=300.0)
        print(f"[mine] 挖矿 ok={ack.get('ok')} {str(ack.get('result'))[:130]}")
    except StardewRestError as exc:
        print(f"[mine] 挖矿 error: {exc}")
        return 1
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--scenario", choices=["fishing", "mine", "both"], default="both")
    args = ap.parse_args()
    rest = StardewRestClient()
    world = WorldData().load()
    svc = MoveDecisionV3Service(world, str(ROOT / "checkpoints" / "movedecision_v3" / "movedecision_2d.onnx"))
    runner = MoveDecisionRunnerV3(rest, world, svc)
    print(f"[state] {where(rest)} {game_clock(rest)}")
    ensure_free(rest)
    rc = 0
    if args.scenario in ("fishing", "both"):
        rc |= do_fishing(rest, world, svc, runner)
    if args.scenario in ("mine", "both"):
        rc |= do_mine(rest, world, svc, runner)
    print(f"[state] {where(rest)} {game_clock(rest)}")
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
