# -*- coding: utf-8 -*-
"""真机 MD v3 多集验收：离线用运行时同口径（复用训练环境实现）规划，可选真机逐格复放。

    runtime\\311\\python.exe scripts\\test_movedecision_v3_gamelive.py --episodes 12 --map Farm
    runtime\\311\\python.exe scripts\\test_movedecision_v3_gamelive.py --episodes 6 --map Farm --execute
"""
from __future__ import annotations

import argparse
import json
import random
import sys
import time
from pathlib import Path

PLUGIN = Path(__file__).resolve().parents[1]
ROOT = PLUGIN.parents[1]
sys.path.insert(0, str(PLUGIN))

from agent import md_obs_v3  # noqa: E402
from agent.move_decision_v3 import DIR_VEC, MoveDecisionV3Service  # noqa: E402
from agent.rest_client import StardewRestClient, StardewRestError  # noqa: E402
from agent.world_data import WorldData  # noqa: E402


def bucket_of(d: int) -> str:
    if d <= 6:
        return "<=6"
    if d <= 20:
        return "7-20"
    return "21-50"


def plan_offline(svc, map_obj, start, goal, hazard, intended, max_steps=160):
    """离线逐格规划（与运行时/训练环境同口径），返回 (actions, positions, ok, reason)。"""
    heat = __import__("numpy").zeros((map_obj.height, map_obj.width), dtype="float32")
    x, y = int(start[0]), int(start[1])
    actions = []
    positions = [(x, y)]
    for _ in range(max_steps):
        if (x, y) == (int(goal[0]), int(goal[1])):
            return actions, positions, True, "arrived"
        path = svc.plan_astar(map_obj, (x, y), goal, forbid=hazard)
        if not path:
            return actions, positions, False, "unreachable"
        waypoint = md_obs_v3.project_lookahead_waypoint(path, (x, y), radius=6)
        action, margin, mask = svc.select(map_obj, (x, y), goal, waypoint, intended, hazard, heat)
        if action < 0 or mask[action] <= 0.5:
            return actions, positions, False, f"illegal_action({action})"
        if action not in (0, 1, 2, 3):
            return actions, positions, False, f"non_move({action})"
        nx, ny = x + DIR_VEC[action][0], y + DIR_VEC[action][1]
        if not (0 <= nx < map_obj.width and 0 <= ny < map_obj.height) or not bool(map_obj.passable[ny, nx]):
            return actions, positions, False, "walk_into_wall"
        heat *= 0.9
        heat[ny, nx] += 1.0
        x, y = nx, ny
        actions.append(action)
        positions.append((x, y))
        if len(positions) >= 10 and len(set(positions[-10:])) <= 2:
            return actions, positions, False, "oscillation"
    return actions, positions, False, "max_steps"


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--episodes", type=int, default=12)
    p.add_argument("--map", default="Farm")
    p.add_argument("--execute", action="store_true", help="离线规划后真机逐格复放")
    p.add_argument("--seed", type=int, default=2026)
    p.add_argument("--out", type=Path, default=ROOT / "outputs" / "md_v3_gamelive.json")
    args = p.parse_args()

    world = WorldData().load()
    onnx = PLUGIN / "checkpoints" / "movedecision_v3" / "movedecision_2d.onnx"
    svc = MoveDecisionV3Service(world, str(onnx), mode="model")
    assert svc.available, "ONNX 未加载"
    map_obj = svc.load_map(world.map_payload(args.map), args.map)
    assert map_obj is not None, f"无 {args.map} 数据"
    rng = random.Random(args.seed)

    cells = [(x, y) for y in range(map_obj.height) for x in range(map_obj.width) if bool(map_obj.passable[y, x])]
    rng.shuffle(cells)

    stats = {"<=6": [0, 0], "7-20": [0, 0], "21-50": [0, 0]}
    records = []
    picked = 0
    for t in cells:
        if picked >= args.episodes:
            break
        s = rng.choice(cells)
        path = svc.plan_astar(map_obj, s, t, forbid=set())
        if not path:
            continue
        dist = len(path) - 1
        b = bucket_of(dist)
        if dist < 4 or dist > 50:
            continue
        if stats[b][0] >= max(2, args.episodes // 3):
            continue
        picked += 1
        hazard = [pp for pp in map_obj.portals if pp != t]
        intended = {t} if t in map_obj.portals else set()
        t0 = time.time()
        actions, positions, ok, reason = plan_offline(svc, map_obj, s, t, hazard, intended)
        el = time.time() - t0
        stats[b][0] += 1
        stats[b][1] += 1 if ok else 0
        print(f"[ep{picked}] {s}->{t} A*={dist}（{b}） steps={len(actions)} "
              f"auto={'OK' if ok else 'FAIL:' + reason} {el*1000:.0f}ms", flush=True)
        records.append({"start": list(s), "goal": list(t), "bucket": b, "astar_len": dist,
                        "model_steps": len(actions), "actions": actions, "auto": ok,
                        "reason": reason, "final_pos": list(positions[-1])})

    print("\n=== 离线纯模型分档（真实地图 + 训练同口径）===")
    n_all = ok_all = 0
    for b in ("<=6", "7-20", "21-50"):
        n, ok = stats[b]
        if n:
            print(f"  {b:6s} eps={n} auto={ok} rate={ok/n:.2f}")
            n_all += n
            ok_all += ok
    if n_all:
        print(f"  overall eps={n_all} auto_rate={ok_all/n_all:.2f}")

    if args.execute and records:
        rest = StardewRestClient()
        meta = (rest.state().get("meta") or {})
        pl = meta.get("player") or {}
        if str(pl.get("location") or "") != args.map:
            print(f"[exec] 玩家不在 {args.map}，跳过真机复放")
        else:
            start = (int(pl.get("tile_x") or 0), int(pl.get("tile_y") or 0))
            arrived_n = 0
            for r in records[:3]:
                goal_t = tuple(r["goal"])
                hazard = [pp for pp in map_obj.portals if pp != goal_t]
                intended = {goal_t} if goal_t in map_obj.portals else set()
                actions, positions, planned, reason = plan_offline(svc, map_obj, start, goal_t, hazard, intended)
                print(f"[exec] start={start} goal={goal_t} 规划 {len(actions)} 步（{reason}）", flush=True)
                bad = 0
                for a in actions:
                    try:
                        ack = rest.step(a)
                    except StardewRestError as exc:
                        print(f"   step error: {exc}")
                        break
                    if not ack.get("ok"):
                        bad += 1
                        if bad >= 2:
                            break
                after = (rest.state().get("meta") or {}).get("player") or {}
                pos = (int(after.get("tile_x") or 0), int(after.get("tile_y") or 0))
                hit = pos == goal_t
                arrived_n += 1 if hit else 0
                print(f"[exec] 实际={pos} 目标={goal_t} -> {'ARRIVED' if hit else 'MISS'}", flush=True)
                start = pos
            print(f"[exec] 真机复放到达 {arrived_n}/{min(3, len(records))}")

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps({"stats": {k: {"eps": v[0], "auto": v[1]} for k, v in stats.items()},
                                    "records": records}, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[report] {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
