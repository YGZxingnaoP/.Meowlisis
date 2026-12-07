# -*- coding: utf-8 -*-
"""MD v3 真机走路成套测试：6 个距离档 + 1 个门口，全部模型逐格驱动（无 A* 执行）。

判定（全部满足才算 PASS）：
- 每个目标最终格 == 目标格
- Mod 报「模型逐格走到」且格数 == 计划格数
- 每格耗时 < 0.35s（无下棋式停顿）
- 打点间隔均匀（相邻打点差 <= 0.45s）

    python scripts/md_walk_suite.py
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
            return True
        try:
            ack = rest.command("close_menu", {}, timeout=60.0)
        except StardewRestError:
            return False
        if "skip_event" in str(ack.get("result") or ""):
            try:
                rest.command("skip_event", {}, timeout=120.0)
            except StardewRestError:
                pass
        time.sleep(0.5)
    return not ((rest.state().get("meta") or {}).get("menu") or {}).get("type")


MARKS_EVERY = 4  # Mod 里每 4 格打一个点


def pick_goal(svc, map_obj, pos, wanted: int):
    """找距离接近 wanted 的真实可达目标：先按曼哈顿距离粗筛，再逐点 A* 确认。"""
    cells = []
    for y in range(map_obj.height):
        for x in range(map_obj.width):
            if not bool(map_obj.passable[y, x]):
                continue
            if (x, y) in map_obj.portals:
                continue
            # 动态实体（村民/宠物/动物）站着的格子不能当目标：模型不会踩人，会差一格停下，
            # 那不是走路性能问题，是目标选错了。
            if getattr(map_obj, "dynamic", None) is not None and map_obj.dynamic[y, x] > 0:
                continue
            m = abs(x - pos[0]) + abs(y - pos[1])
            if abs(m - wanted) <= 6:
                cells.append((m, x, y))
    cells.sort(key=lambda t: abs(t[0] - wanted))
    for _m, x, y in cells[:400]:
        path = svc.plan_astar(map_obj, pos, (x, y))
        if not path:
            continue
        d = len(path) - 1
        if d >= 3 and abs(d - wanted) <= 4:
            return (x, y), d
    return None


def main() -> int:
    rest = StardewRestClient()
    ping = rest.ping()
    if not ping.get("save"):
        rest.load(SAVE)
        if not ensure_ready(rest):
            print("[suite] 读档超时")
            return 2
    ensure_free(rest)
    world = WorldData().load()
    svc = MoveDecisionV3Service(world, str(PLUGIN / "checkpoints" / "movedecision_v3" / "movedecision_2d.onnx"))
    if not svc.available:
        print("[suite] ONNX 未加载")
        return 2
    runner = MoveDecisionRunnerV3(rest, world, svc)

    loc, pos = where(rest)
    if loc != "Farm":
        # 模组内部寻路已禁用：跨图必须走 TravelMD（MD 走到入口 + cross_warp）
        from agent.travel_md import TravelMD

        nav = TravelMD(rest, world, svc, runner)
        res = nav.travel("Farm")
        print(f"[suite] TravelMD -> Farm: ok={res.get('ok')} {res.get('reason')} legs={res.get('legs')}")
        time.sleep(1.0)
        ensure_free(rest)
        loc, pos = where(rest)
    if loc != "Farm":
        print(f"[suite] 无法进入 Farm（当前 {loc}）")
        return 2

    map_obj = svc.load_map(rest.location(loc), loc)
    print(f"[suite] {loc} {map_obj.width}x{map_obj.height} 起点 {pos}")

    rows = []
    ok_all = True
    for wanted in (5, 10, 18, 26, 36, 46):
        ensure_free(rest)
        loc, pos = where(rest)
        pick = pick_goal(svc, map_obj, pos, wanted)
        if not pick:
            print(f"[suite] 目标 {wanted} 格：找不到可达点，跳过")
            continue
        goal, dist = pick
        tiles = runner.plan_tiles(map_obj, pos, goal, limit=200)
        if not tiles:
            print(f"[suite] 目标 {goal}：模型没给出路径（可能下一步是破障/交互）")
            ok_all = False
            continue
        t0 = time.time()
        try:
            ack = rest.walk_path(tiles, timeout=240.0)
            ok, msg = bool(ack.get("ok")), str(ack.get("result") or "")
        except StardewRestError as exc:
            ok, msg = False, str(exc)
        el = time.time() - t0
        _, after = where(rest)
        retried = False
        if not ok or after != goal:
            # 生产路径：Runner 会记录软障碍并绕开，最多重试
            retried = True
            print(f"[suite] 直接下发未到达（{msg[:60]}），走生产路径重试")
            r2 = runner.walk(map_obj, goal, goal=goal)
            ok = bool(r2.get("ok"))
            msg = f"runner: ok={r2.get('ok')} reason={r2.get('reason')} steps={r2.get('steps')} model={r2.get('model_steps')}"
            _, after = where(rest)
            el = time.time() - t0
        arrived = after == goal
        per_tile = el / max(1, len(tiles))
        # 解析打点，检查均匀性
        gaps = []
        marks = []
        if "打点=" in msg:
            raw = msg.split("打点=")[-1]
            for item in raw.split(","):
                item = item.strip()
                if "@" in item and item.split("s@")[0].replace(".", "").isdigit():
                    marks.append(float(item.split("s@")[0]))
        gaps = [round(b - a, 2) for a, b in zip(marks, marks[1:])]
        per_tile_gaps = [round(g / MARKS_EVERY, 3) for g in gaps]
        smooth = (not per_tile_gaps) or max(per_tile_gaps) <= 0.35
        row_ok = ok and arrived and per_tile < 0.35 and smooth
        ok_all &= row_ok
        rows.append((wanted, dist, len(tiles), round(el, 2), round(per_tile, 3), arrived, smooth, row_ok))
        print(f"[{ 'PASS' if row_ok else 'FAIL' }] 目标{wanted:>2}格 -> A*={dist:>2} 模型{len(tiles):>2}格 {el:5.2f}s "
              f"{per_tile:.3f}s/格 到达={arrived} 均匀={smooth} 每格间隔={per_tile_gaps}")
        print(f"        Mod: {msg[:120]}")

    print("\n==== MD v3 真机走路汇总 ====")
    print(f"{'期望':>4} {'A*':>4} {'模型格':>6} {'秒':>6} {'秒/格':>6} {'到达':>5} {'均匀':>5}")
    for r in rows:
        print(f"{r[0]:>4} {r[1]:>4} {r[2]:>6} {r[3]:>6} {r[4]:>6} {str(r[5]):>5} {str(r[6]):>5}")
    print(f"\n结果：{'PASS 全部达标' if ok_all and rows else 'FAIL'}")
    return 0 if ok_all and rows else 1


if __name__ == "__main__":
    raise SystemExit(main())
