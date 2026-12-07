# -*- coding: utf-8 -*-
"""真机验收：①走路流畅度（批量规划后的每格耗时）②NPC 追踪 ③矿洞挖石头用对工具。

    python scripts/test_tracking_and_smooth.py --all
    python scripts/test_tracking_and_smooth.py --smooth
"""
from __future__ import annotations

import argparse
import random
import sys
import time
from pathlib import Path

PLUGIN = Path(__file__).resolve().parents[1]
ROOT = PLUGIN.parents[1]
sys.path.insert(0, str(PLUGIN))

from agent.move_decision_v3 import MoveDecisionRunnerV3, MoveDecisionV3Service  # noqa: E402
from agent.rest_client import StardewRestClient, StardewRestError  # noqa: E402
from agent.world_data import WorldData  # noqa: E402


def where(rest):
    pl = (rest.state().get("meta") or {}).get("player") or {}
    return str(pl.get("location") or ""), (int(pl.get("tile_x") or 0), int(pl.get("tile_y") or 0))


def ensure_free(rest) -> None:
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
        time.sleep(0.8)


def test_smooth(rest, svc, runner) -> int:
    loc, pos = where(rest)
    if loc not in ("Farm",):
        rest.command("travel_to", {"location": "Farm", "detour": True}, timeout=300.0)
        time.sleep(1.0)
        loc, pos = where(rest)
    m = svc.load_map(rest.location(loc), loc)
    rng = random.Random(7)
    cells = [(x, y) for y in range(m.height) for x in range(m.width) if m.passable[y, x]]
    rng.shuffle(cells)
    goal = None
    for t in cells:
        p = svc.plan_astar(m, pos, t)
        if p and 15 <= len(p) - 1 <= 22:
            goal = t
            break
    if not goal:
        print("[smooth] 没找到合适目标")
        return 1
    dist = len(svc.plan_astar(m, pos, goal)) - 1
    print(f"[smooth] {pos} -> {goal} 距离 {dist} 格，批量 12 格/次")
    t0 = time.time()
    res = runner.walk(m, goal, goal=goal, batch=12,
                      on_progress=lambda s: print("   ", s, f"{time.time()-t0:.1f}s"))
    el = time.time() - t0
    loc2, pos2 = where(rest)
    steps = int(res.get("steps") or 0)
    print(f"[smooth] ok={res.get('ok')} steps={steps} 用时 {el:.2f}s -> 每格 {el/max(1,steps):.3f}s "
          f"（含一次状态读取/12 格）到达={pos2 == goal}")
    return 0 if pos2 == goal else 1


def test_track(rest, world, svc, runner) -> int:
    """按 /world/npcs_and_pets 的实时归属选目标：先同图，再挑最近可去的地图。"""
    ensure_free(rest)
    npcs = rest.npcs_and_pets().get("npcs") or []
    if not npcs:
        print("[track] 世界索引返回 0 个 NPC")
        return 1
    loc, pos = where(rest)
    same = [n for n in npcs if str(n.get("map")) == loc]
    target = None
    if same:
        target = sorted(same, key=lambda n: abs(int(n["position"][0]) - pos[0]) + abs(int(n["position"][1]) - pos[1]))[0]
        print(f"[track] 同图 NPC {target['name']} @ {target['position']}")
    else:
        # 挑一个室内小图（房子/商店）里的 NPC，走过去再追
        prefer = ("SeedShop", "JoshHouse", "HaleyHouse", "SamHouse", "Blacksmith", "Saloon")
        cand = [n for n in npcs if str(n.get("map")) in prefer]
        if not cand:
            print("[track] 没有可去的 NPC")
            return 1
        target = cand[0]
        print(f"[track] 去 {target['map']} 找 {target['name']} @ {target['position']}")
        try:
            ack = rest.command("travel_to", {"location": target["map"], "detour": True}, timeout=300.0)
        except StardewRestError as exc:
            print(f"[track] travel error {exc}")
            return 1
        print(f"[track] travel ok={ack.get('ok')} {str(ack.get('result'))[:90]}")
        time.sleep(1.2)
        ensure_free(rest)
        loc2, _ = where(rest)
        if loc2 != target["map"]:
            print(f"[track] 没到达 {target['map']}（现在 {loc2}）")
            return 1
    name = str(target["name"])
    print(f"[track] 开始追 {name} @ {loc} {pos}")
    t0 = time.time()
    try:
        ack = rest.track_npc(name, timeout=240.0)
        ok = bool(ack.get("ok"))
        msg = str(ack.get("result"))[:160]
    except StardewRestError as exc:
        ok, msg = False, str(exc)
    el = time.time() - t0
    time.sleep(0.8)
    loc3, pos3 = where(rest)
    after = next((n for n in (rest.npcs_and_pets().get("npcs") or []) if str(n.get("name")) == name), None)
    dist = None
    if after:
        ax, ay = after["position"]
        dist = abs(int(ax) - pos3[0]) + abs(int(ay) - pos3[1])
    print(f"[track] ok={ok} {el:.1f}s -> {loc3} {pos3} 与 {name} 距离={dist} msg={msg}")
    return 0 if ok and (dist is None or dist <= 3) else 1


def test_mine_tool(rest, svc, runner) -> int:
    loc, pos = where(rest)
    if not loc.lower().startswith(("mine", "underground")):
        try:
            rest.command("travel_to", {"location": "Mine", "detour": True}, timeout=600.0)
        except StardewRestError:
            return 1
        time.sleep(1.5)
        ensure_free(rest)
        loc, pos = where(rest)
    m = svc.load_map(rest.location(loc), loc)
    if m is None:
        return 1
    best = None
    for y in range(max(0, pos[1] - 14), min(m.height, pos[1] + 15)):
        for x in range(max(0, pos[0] - 14), min(m.width, pos[0] + 15)):
            if not m.destructible[y, x]:
                continue
            for dx, dy in ((0, 1), (0, -1), (1, 0), (-1, 0)):
                sx, sy = x + dx, y + dy
                if 0 <= sx < m.width and 0 <= sy < m.height and m.passable[sy, sx] \
                        and svc.plan_astar(m, pos, (sx, sy), allow_destroy=True, max_break_cost=5):
                    best = ((x, y), (sx, sy))
                    break
            if best:
                break
        if best:
            break
    if not best:
        print("[mine] 附近没有可挖目标")
        return 1
    rock, stand = best
    tool = MoveDecisionV3Service.tool_for_tile(m, rock[0], rock[1])
    print(f"[mine] {loc} 石头 {rock} 应使用工具={tool}，先走到 {stand}")
    res = runner.walk(m, stand, goal=stand, allow_destroy=True, max_break_cost=5, batch=10)
    print(f"[mine] walk ok={res.get('ok')} steps={res.get('steps')} model_steps={res.get('model_steps')}")
    try:
        ack = rest.command("use_tool", {"tool": tool, "x": rock[0], "y": rock[1], "times": 3}, timeout=300.0)
        print(f"[mine] use_tool({tool}) ok={ack.get('ok')} {str(ack.get('result'))[:140]}")
        return 0 if ack.get("ok") else 1
    except StardewRestError as exc:
        print(f"[mine] error {exc}")
        return 1


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--smooth", action="store_true")
    ap.add_argument("--track", action="store_true")
    ap.add_argument("--mine", action="store_true")
    ap.add_argument("--all", action="store_true")
    args = ap.parse_args()
    if not any((args.smooth, args.track, args.mine, args.all)):
        args.all = True
    rest = StardewRestClient()
    world = WorldData().load()
    svc = MoveDecisionV3Service(world, str(PLUGIN / "checkpoints" / "movedecision_v3" / "movedecision_2d.onnx"))
    runner = MoveDecisionRunnerV3(rest, world, svc)
    ensure_free(rest)
    rc = 0
    if args.smooth or args.all:
        rc |= test_smooth(rest, svc, runner)
    if args.track or args.all:
        rc |= test_track(rest, world, svc, runner)
    if args.mine or args.all:
        rc |= test_mine_tool(rest, svc, runner)
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
