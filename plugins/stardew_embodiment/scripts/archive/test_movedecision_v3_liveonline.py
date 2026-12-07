# -*- coding: utf-8 -*-
"""真机 MD v3 在线验收：每步读真实玩家位置重新决策（= 生产路径 MoveDecisionRunnerV3.walk）。

    runtime\\311\\python.exe scripts\\test_movedecision_v3_liveonline.py --episodes 6 --map Farm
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
from agent.move_decision_v3 import MoveDecisionRunnerV3, MoveDecisionV3Service  # noqa: E402
from agent.rest_client import StardewRestClient  # noqa: E402
from agent.world_data import WorldData  # noqa: E402


def bucket_of(d: int) -> str:
    if d <= 6:
        return "<=6"
    if d <= 20:
        return "7-20"
    return "21-50"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--episodes", type=int, default=6)
    ap.add_argument("--map", default="Farm")
    ap.add_argument("--seed", type=int, default=99)
    ap.add_argument("--out", type=Path, default=ROOT / "outputs" / "md_v3_liveonline.json")
    args = ap.parse_args()

    rest = StardewRestClient()
    world = WorldData().load()
    onnx = PLUGIN / "checkpoints" / "movedecision_v3" / "movedecision_2d.onnx"
    svc = MoveDecisionV3Service(world, str(onnx), mode="model")
    runner = MoveDecisionRunnerV3(rest, world, svc)
    # 用游戏实时地图（/world/location），而不是 12-05 的导出快照：存档里新长的树/石头会让快照过期
    live_payload = rest.location(args.map)
    map_obj = svc.load_map(live_payload, args.map)
    print(f"[live-map] {args.map} {map_obj.width}x{map_obj.height} passable={int(map_obj.passable.sum())} "
          f"portals={len(map_obj.portals)}（来自 /world/location 实时导出）")
    rng = random.Random(args.seed)

    stats = {"<=6": [0, 0], "7-20": [0, 0], "21-50": [0, 0]}
    records = []
    for ep in range(args.episodes):
        meta = (rest.state().get("meta") or {})
        pl = meta.get("player") or {}
        if str(pl.get("location") or "") != args.map:
            print(f"[live] 玩家在 {pl.get('location')}，先 travel_to {args.map}")
            rest.command("travel_to", {"location": args.map, "detour": True}, timeout=240.0)
            time.sleep(1.0)
            meta = (rest.state().get("meta") or {})
            pl = meta.get("player") or {}
        start = (int(pl.get("tile_x") or 0), int(pl.get("tile_y") or 0))
        # 目标：按档位挑可达点
        cells = [(x, y) for y in range(map_obj.height) for x in range(map_obj.width)
                 if bool(map_obj.passable[y, x]) and (x, y) not in map_obj.portals]
        rng.shuffle(cells)
        goal = None
        want = ("<=6", "7-20", "21-50")[ep % 3]
        for t in cells:
            path = svc.plan_astar(map_obj, start, t)
            if not path:
                continue
            d = len(path) - 1
            if bucket_of(d) == want and d >= 4:
                goal = t
                break
        if goal is None:
            print(f"[ep{ep}] 找不到 {want} 档目标，跳过")
            continue
        path = svc.plan_astar(map_obj, start, goal)
        dist = len(path) - 1
        print(f"\n[ep{ep}] {start} -> {goal} A*={dist}（{want}）", flush=True)
        t0 = time.time()
        res = runner.walk(map_obj, goal, goal=goal,
                          hazard=[pp for pp in map_obj.portals if pp != goal])
        el = time.time() - t0
        auto = bool(res.get("ok")) and not res.get("fallback")
        stats[want][0] += 1
        stats[want][1] += 1 if auto else 0
        print(f"   ok={res.get('ok')} fallback={res.get('fallback')} reason={res.get('reason')} "
              f"steps={res.get('steps')} model_steps={res.get('model_steps')} {el:.1f}s", flush=True)
        records.append({"start": list(start), "goal": list(goal), "astar_len": dist, "bucket": want,
                        "auto": auto, "result": res, "elapsed": round(el, 1)})

    print("\n=== 真机在线分档（纯模型，A* 兜底不计 auto）===")
    n_all = ok_all = 0
    for b in ("<=6", "7-20", "21-50"):
        n, ok = stats[b]
        if n:
            print(f"  {b:6s} eps={n} auto={ok} rate={ok/n:.2f}")
            n_all += n
            ok_all += ok
    if n_all:
        print(f"  overall eps={n_all} auto_rate={ok_all/n_all:.2f}")
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps({"stats": {k: {"eps": v[0], "auto": v[1]} for k, v in stats.items()},
                                    "records": records}, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[report] {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
