# -*- coding: utf-8 -*-
"""量化「流畅度」：走路 / 追踪期间每 100ms 采样玩家格子，统计换格间隔与停顿。

判定标准（严格）：
- 正常走路 4.3 格/秒 → 换格间隔应集中在 0.20~0.30s
- 出现 >0.6s 的换格间隔 = 明显停顿（下棋感）

    python scripts/measure_motion_continuity.py --mode walk  --tiles 14
    python scripts/measure_motion_continuity.py --mode track --npc Shane
"""
from __future__ import annotations

import argparse
import sys
import threading
import time
from pathlib import Path

PLUGIN = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN))

from agent.rest_client import StardewRestClient, StardewRestError  # noqa: E402
from agent.world_data import WorldData  # noqa: E402
from agent.move_decision_v3 import MoveDecisionV3Service, MoveDecisionRunnerV3  # noqa: E402


def where(rest):
    pl = (rest.state().get("meta") or {}).get("player") or {}
    return str(pl.get("location") or ""), (int(pl.get("tile_x") or 0), int(pl.get("tile_y") or 0))


def ensure_free(rest) -> None:
    """清掉挡路的对话框/剧情事件（存在时移动会全部失败）。"""
    for _ in range(4):
        m = (rest.state().get("meta") or {}).get("menu") or {}
        if not m.get("type"):
            return
        try:
            ack = rest.command("close_menu", {}, timeout=60.0)
        except StardewRestError:
            return
        text = str(ack.get("result") or "")
        if "skip_event" in text:
            try:
                rest.command("skip_event", {}, timeout=120.0)
            except StardewRestError:
                pass
        time.sleep(0.6)


def sampler(rest, seconds, out, stop):
    t0 = time.time()
    while not stop.is_set() and time.time() - t0 < seconds:
        try:
            pl = (rest.state().get("meta") or {}).get("player") or {}
            out.append((round(time.time() - t0, 3), int(pl.get("tile_x") or -1), int(pl.get("tile_y") or -1)))
        except StardewRestError:
            pass
        time.sleep(0.1)


def report(samples, label):
    changes, prev = [], None
    for t, x, y in samples:
        if prev is not None and (x, y) != prev:
            changes.append(t)
        prev = (x, y)
    gaps = [round(b - a, 2) for a, b in zip(changes, changes[1:])]
    uniq = len({(x, y) for _, x, y in samples})
    print(f"[{label}] 采样 {len(samples)} 次 / 不同格 {uniq} / 换格 {len(changes)} 次")
    if not gaps:
        print(f"[{label}] 没有发生移动")
        return False
    stalls = [g for g in gaps if g > 0.6]
    print(f"[{label}] 换格间隔 min={min(gaps)} mean={sum(gaps)/len(gaps):.2f} max={max(gaps)} 停顿(>0.6s)={len(stalls)}")
    print(f"[{label}] 全部间隔={gaps}")
    return len(gaps) >= 3 and not stalls


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["walk", "track"], required=True)
    ap.add_argument("--tiles", type=int, default=14)
    ap.add_argument("--npc", default="")
    ap.add_argument("--seconds", type=float, default=14.0)
    args = ap.parse_args()

    rest = StardewRestClient()
    world = WorldData().load()
    svc = MoveDecisionV3Service(world, str(PLUGIN / "checkpoints" / "movedecision_v3" / "movedecision_2d.onnx"))
    runner = MoveDecisionRunnerV3(rest, world, svc)
    samples: list = []
    stop = threading.Event()

    if args.mode == "walk":
        ensure_free(rest)
        loc, pos = where(rest)
        # 小地图（室内）放不下 14 格直线，先去农场这种大地图
        if loc in ("FarmHouse", "SeedShop", "JoshHouse", "HaleyHouse", "SamHouse", "Saloon", "Blacksmith"):
            try:
                rest.command("travel_to", {"location": "Farm", "detour": True}, timeout=300.0)
            except StardewRestError:
                pass
            time.sleep(1.5)
            ensure_free(rest)
            loc, pos = where(rest)
        map_obj = svc.load_map(rest.location(loc), loc)
        if map_obj is None:
            print(f"[walk] 无地图数据 {loc}")
            return 1
        goal, dist = None, 0
        # 取一个距离合适、且模型 A* 可达的真实格
        for radius in (args.tiles, args.tiles + 4, args.tiles + 8):
            for dy in (-1, 1, 0):
                for dx in (-1, 0, 1):
                    if dx == 0 and dy == 0:
                        continue
                    tx, ty = pos[0] + dx * radius, pos[1] + dy * radius
                    if not (0 <= tx < map_obj.width and 0 <= ty < map_obj.height):
                        continue
                    path = svc.plan_astar(map_obj, pos, (tx, ty))
                    if path and len(path) - 1 >= 8:
                        goal, dist = (tx, ty), len(path) - 1
                        break
                if goal:
                    break
            if goal:
                break
        if not goal:
            print("[walk] 找不到可达目标")
            return 1
        tiles = runner.plan_tiles(map_obj, pos, goal, limit=120)
        print(f"[walk] {loc} {pos} -> {goal}（A*={dist}）模型规划 {len(tiles)} 格，一次下发")
        th = threading.Thread(target=sampler, args=(rest, args.seconds + 2, samples, stop), daemon=True)
        th.start()
        t0 = time.time()
        try:
            ack = rest.walk_path(tiles, timeout=args.seconds + 30)
            ok, msg = bool(ack.get("ok")), str(ack.get("result"))[:80]
        except StardewRestError as exc:
            ok, msg = False, str(exc)[:80]
        el = time.time() - t0
        stop.set()
        th.join(timeout=3)
        loc2, pos2 = where(rest)
        print(f"[walk] 结果 ok={ok} {el:.2f}s -> {pos2}（目标 {goal}）msg={msg}")
        good = report(samples, "walk")
        return 0 if good and pos2 == goal else 1

    # track
    name = args.npc
    if not name:
        npcs = rest.npcs_and_pets().get("npcs") or []
        if not npcs:
            print("[track] 没有 NPC")
            return 1
        name = str(npcs[0]["name"])
    info = next((n for n in (rest.npcs_and_pets().get("npcs") or []) if str(n.get("name")) == name), None)
    if info is None:
        print(f"[track] 找不到 {name}")
        return 1
    npc_map = str(info.get("map"))
    loc, pos = where(rest)
    if loc != npc_map:
        for _ in range(3):
            try:
                rest.command("travel_to", {"location": npc_map, "detour": True}, timeout=300.0)
            except StardewRestError:
                pass
            time.sleep(1.2)
            loc, pos = where(rest)
            if loc == npc_map:
                break
    if loc != npc_map:
        print(f"[track] 到不了 {npc_map}（现在 {loc}）")
        return 1
    a = (where(rest)[1], time.time())
    time.sleep(3.0)
    b = (where(rest)[1], time.time())
    print(f"[track] {name}@ {npc_map} 玩家 3 秒内 {a[0]} -> {b[0]}")
    th = threading.Thread(target=sampler, args=(rest, args.seconds + 2, samples, stop), daemon=True)
    th.start()
    t0 = time.time()
    try:
        ack = rest.track_npc(name, timeout=args.seconds + 20)
        ok, msg = bool(ack.get("ok")), str(ack.get("result"))[:80]
    except StardewRestError as exc:
        ok, msg = False, str(exc)[:80]
    el = time.time() - t0
    stop.set()
    th.join(timeout=3)
    loc2, pos2 = where(rest)
    after = next((n for n in (rest.npcs_and_pets().get("npcs") or []) if str(n.get("name")) == name), None)
    dist = None
    if after:
        q = after.get("position") or [0, 0]
        dist = abs(int(q[0]) - pos2[0]) + abs(int(q[1]) - pos2[1])
    print(f"[track] 结果 ok={ok} {el:.2f}s 玩家 {loc2}{pos2} 距 {name}={dist} msg={msg}")
    good = report(samples, "track")
    return 0 if good and ok and (dist is None or dist <= 3) else 1


if __name__ == "__main__":
    raise SystemExit(main())
