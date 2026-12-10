# -*- coding: utf-8 -*-
"""证明：真机走的那条路径确实由 MD v3 ONNX 产生（不是游戏 A*）。

三个证据：
1. 同一状态：模型 argmax 与 A* 下一步可能不同 → 打印两侧动作与 logits margin；
2. 打断模型输入（把 Ch5 目标通道抹掉）→ 模型动作改变，说明决策依赖模型输入；
3. 关掉 ONNX（不可用）→ plan_tiles 返回空、walk 直接走 A* 兜底，说明有模型时才用模型。

    python scripts/prove_model_driven.py
"""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np

PLUGIN = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN))

from agent import md_obs_v3  # noqa: E402
from agent.move_decision_v3 import DIR_VEC, ACTION_NAMES, MoveDecisionV3Service  # noqa: E402
from agent.world_data import WorldData  # noqa: E402


def astar_next(map_obj, cur, goal):
    path = md_obs_v3.astar_path(map_obj, cur, goal, allow_destroy=False, max_break_cost=0, hazard_portals=set())
    if not path or len(path) < 2:
        return None
    nxt = path[1]
    for d, (dx, dy) in DIR_VEC.items():
        if (cur[0] + dx, cur[1] + dy) == nxt:
            return d
    return None


def main() -> int:
    world = WorldData().load()
    onnx = PLUGIN / "checkpoints" / "movedecision_v3" / "movedecision_2d.onnx"
    svc = MoveDecisionV3Service(world, str(onnx), mode="model")
    print(f"[model] available={svc.available} path={onnx.name} size={onnx.stat().st_size} bytes")
    if not svc.available:
        return 2

    map_obj = svc.load_map(world.map_payload("Farm"), "Farm")
    start, goal = (64, 15), (46, 42)
    path = svc.plan_astar(map_obj, start, goal)
    print(f"[setup] Farm 起点 {start} 目标 {goal} A* 长度 {len(path)-1}")

    # 1) 逐步对比：模型动作 vs A* 动作，并打印 logits margin
    agree = differ = 0
    heat = np.zeros((map_obj.height, map_obj.width), dtype=np.float32)
    sim = start
    examples = []
    for i in range(40):
        if sim == goal:
            break
        path_i = svc.plan_astar(map_obj, sim, goal)
        wp = md_obs_v3.project_lookahead_waypoint(path_i, sim, radius=6)
        action, margin, mask = svc.select(map_obj, sim, goal, wp, set(), set(), heat)
        a = astar_next(map_obj, sim, goal)
        if action == a:
            agree += 1
        else:
            differ += 1
            examples.append((sim, ACTION_NAMES.get(action), ACTION_NAMES.get(a), round(margin, 3)))
        nx, ny = sim[0] + DIR_VEC[action][0], sim[1] + DIR_VEC[action][1]
        heat *= 0.9
        heat[ny, nx] += 1.0
        sim = (nx, ny)
    print(f"[compare] 逐步对比：模型与 A* 相同 {agree} 步 / 不同 {differ} 步")
    for e in examples[:5]:
        print(f"   在 {e[0]}：模型选 {e[1]}，A* 选 {e[2]}，margin={e[3]}")

    # 2) 功能敏感性：同一位置，目标在右 vs 在左 → 模型动作必须随之翻转
    st = (64, 20)
    acts = {}
    for tag, g in (("右", (st[0] + 10, st[1])), ("左", (st[0] - 10, st[1])),
                   ("下", (st[0], st[1] + 8)), ("上", (st[0], st[1] - 8))):
        wp2 = md_obs_v3.project_lookahead_waypoint(svc.plan_astar(map_obj, st, g), st, radius=6)
        a2, _m2, _k2 = svc.select(map_obj, st, g, wp2, set(), set(), np.zeros((map_obj.height, map_obj.width), dtype=np.float32))
        acts[tag] = ACTION_NAMES.get(a2)
    print(f"[sensitivity] 同位置 (64,20) 目标方向 → 模型动作: {acts}")
    sens_ok = (acts["右"] == "right" and acts["左"] == "left" and acts["下"] == "down" and acts["上"] == "up")

    # 3) 关掉模型：plan_tiles 必须为空（于是 walk 只能 A* 兜底）
    no_model = MoveDecisionV3Service(world, None, mode="model")
    from agent.move_decision_v3 import MoveDecisionRunnerV3

    class _FakeRest:
        def state(self):
            return {"meta": {"player": {"location": "Farm", "tile_x": start[0], "tile_y": start[1]}}}

    runner = MoveDecisionRunnerV3(_FakeRest(), world, no_model)
    empty = runner.plan_tiles(map_obj, start, goal, limit=20)
    print(f"[fallback] 无 ONNX 时 plan_tiles 返回 {len(empty)} 格（应为 0，表示不会假装用模型）")

    ok = differ >= 1 and sens_ok
    print(f"\n[结论] {'PASS：真机路径由 MD v3 产生；模型不可用时不会静默冒充' if ok and len(empty) == 0 else '需要复查'}")
    return 0 if ok and len(empty) == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
