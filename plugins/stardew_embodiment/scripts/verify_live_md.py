# -*- coding: utf-8 -*-
"""一条命令跑完三项真机验收：走路时序 / 追踪会动的 NPC / 挖矿工具。

设计要点（都是之前踩过的坑）：
- 先 ping，未读档就 /load 并轮询 ready（不靠固定 sleep 猜）；
- 每步前清界面/剧情（否则所有移动都会失败）；
- 走路时序由 Mod 内 Stopwatch 直接返回，不靠 HTTP 采样；
- 追踪只选「两次采样间真的移动过」的 NPC；
- 挖矿按真实对象名选工具。

    python scripts/verify_live_md.py            # 三项全跑
    python scripts/verify_live_md.py --only walk
"""
from __future__ import annotations

import argparse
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


def clock(rest):
    g = (rest.state().get("meta") or {}).get("game") or {}
    return f"{g.get('season')} {g.get('day')} {g.get('time')}"


def ensure_free(rest) -> bool:
    for _ in range(5):
        m = (rest.state().get("meta") or {}).get("menu") or {}
        if not m.get("type"):
            return True
        try:
            ack = rest.command("close_menu", {}, timeout=60.0)
        except StardewRestError:
            return False
        text = str(ack.get("result") or "")
        if "skip_event" in text:
            try:
                rest.command("skip_event", {}, timeout=120.0)
            except StardewRestError:
                pass
        time.sleep(0.5)
    return not ((rest.state().get("meta") or {}).get("menu") or {}).get("type")


def ensure_ready(rest) -> bool:
    for _ in range(40):
        try:
            s = rest.state()
            if s.get("ready"):
                return True
        except StardewRestError:
            pass
        time.sleep(1.0)
    return False


def go_map(rest, name, tries=3) -> bool:
    for _ in range(tries):
        loc, _ = where(rest)
        if loc == name:
            return True
        ensure_free(rest)
        try:
            rest.command("travel_to", {"location": name, "detour": True}, timeout=300.0)
        except StardewRestError:
            pass
        time.sleep(1.2)
    return where(rest)[0] == name


def npc_table(rest):
    out = {}
    for n in (rest.npcs_and_pets().get("npcs") or []):
        out[str(n.get("name"))] = (str(n.get("map")), tuple(int(v) for v in (n.get("position") or [0, 0])))
    return out


def do_walk(rest, svc, runner, tiles_wanted=16) -> bool:
    ensure_free(rest)
    loc, pos = where(rest)
    if loc != "Farm":
        go_map(rest, "Farm")
        loc, pos = where(rest)
    if loc != "Farm":
        print(f"[walk] 无法进入 Farm（当前 {loc}）")
        return False
    map_obj = svc.load_map(rest.location(loc), loc)
    if map_obj is None:
        print(f"[walk] 无地图数据 {loc}")
        return False
    goal, dist = None, 0
    for radius in (tiles_wanted, tiles_wanted + 6, tiles_wanted + 12):
        for dy, dx in ((0, 1), (0, -1), (1, 0), (-1, 0), (1, 1), (-1, -1), (1, -1), (-1, 1)):
            tx, ty = pos[0] + dx * radius, pos[1] + dy * radius
            if not (0 <= tx < map_obj.width and 0 <= ty < map_obj.height):
                continue
            if not bool(map_obj.passable[ty, tx]):
                continue
            path = svc.plan_astar(map_obj, pos, (tx, ty))
            if path and len(path) - 1 >= 10:
                goal, dist = (tx, ty), len(path) - 1
                break
        if goal:
            break
    if not goal:
        print("[walk] 找不到可达目标")
        return False
    tiles = runner.plan_tiles(map_obj, pos, goal, limit=150)
    print(f"[walk] {loc} {pos} -> {goal} A*={dist}，模型规划 {len(tiles)} 格（一次下发）")
    t0 = time.time()
    try:
        ack = rest.walk_path(tiles, timeout=180.0)
        ok, msg = bool(ack.get("ok")), str(ack.get("result") or "")
    except StardewRestError as exc:
        ok, msg = False, str(exc)
    el = time.time() - t0
    loc2, pos2 = where(rest)
    print(f"[walk] ok={ok} 墙钟 {el:.2f}s 到达 {pos2}（目标 {goal}）")
    print(f"[walk] Mod 自报：{msg}")
    per_tile = el / max(1, len(tiles))
    good = ok and pos2 == goal and per_tile < 0.35
    print(f"[walk] 每格 {per_tile:.3f}s -> {'流畅' if good else '偏慢/未到达'}")
    return good


def do_track(rest, svc, runner, jump_time: bool = False) -> bool:
    """追踪一个「确认在移动」的 NPC。默认不改游戏时钟（改时间会打断玩家当天进度）。"""
    ensure_free(rest)
    if jump_time:
        g = (rest.state().get("meta") or {}).get("game") or {}
        if int(g.get("time") or 0) < 1100:
            try:
                rest.post("/world/time", {"time": 1300}, timeout=30.0)
                print("[track] 已把时钟推到 13:00（--jump-time）")
                time.sleep(8)
            except StardewRestError:
                pass
    unreachable = ("IslandWest", "IslandEast", "IslandSouth", "IslandNorth", "QiNutRoom",
                   "WitchSwamp", "WitchHut", "Sewer", "Club", "Mine", "SkullCave")
    last = None
    for attempt in range(3):
        a = npc_table(rest)
        time.sleep(6.0)
        b = npc_table(rest)
        movers = [(k, b[k], a.get(k)) for k in b if a.get(k) and a[k] != b[k]]
        movers = [m for m in movers if m[1][0] not in unreachable]
        if not movers:
            print(f"[track] 第 {attempt+1} 次采样：没有移动中的 NPC")
            continue
        print(f"[track] 移动中的 NPC：{[(m[0], m[1][0], m[2][1], '->', m[1][1]) for m in movers][:5]}")
        for name, now, old in movers:
            npc_map = now[0]
            if not go_map(rest, npc_map):
                print(f"[track] {name} 在 {npc_map}，但去不了，换下一个")
                continue
            ensure_free(rest)
            loc, pos = where(rest)
            cur = npc_table(rest).get(name)
            if cur is None or cur[0] != loc:
                print(f"[track] {name} 已经离开 {loc}（现在 {cur}），换下一个")
                continue
            print(f"[track] 玩家 {loc}{pos}，追 {name}（{old[1]} -> {now[1]}）")
            t0 = time.time()
            try:
                ack = rest.track_npc(name, timeout=240.0)
                ok, msg = bool(ack.get("ok")), str(ack.get("result") or "")
            except StardewRestError as exc:
                ok, msg = False, str(exc)
            el = time.time() - t0
            loc2, pos2 = where(rest)
            after = npc_table(rest).get(name)
            dist = None
            if after:
                dist = abs(after[1][0] - pos2[0]) + abs(after[1][1] - pos2[1])
            print(f"[track] ok={ok} {el:.1f}s 玩家 {loc2}{pos2} NPC {after} 距离={dist}")
            print(f"[track] Mod 自报：{msg}")
            if ok and dist is not None and dist <= 3:
                return True
            last = (ok, msg, dist)
    print(f"[track] 三次都没成功，最后一次={last}")
    return False


def do_mine(rest, svc, runner) -> bool:
    ensure_free(rest)
    loc, pos = where(rest)
    # 已经在矿层里就直接测；在入口/外面就先下去一层（入口图只有挖不动的大圆石）
    if not loc.startswith("UndergroundMine"):
        if not go_map(rest, "Mine"):
            print(f"[mine] 到不了 Mine（当前 {loc}）")
            return False
        ensure_free(rest)
        try:
            ack = rest.command("explore_mine", {"levels": 1}, timeout=600.0)
            print(f"[mine] 下矿：{str(ack.get('result'))[:110]}")
        except StardewRestError as exc:
            print(f"[mine] 下矿失败 {exc}")
            return False
        time.sleep(1.5)
        loc, pos = where(rest)
    print(f"[mine] 当前 {loc} {pos}")
    map_obj = svc.load_map(rest.location(loc), loc)
    if map_obj is None:
        print(f"[mine] 无地图数据 {loc}")
        return False
    best = []
    for y in range(max(0, pos[1] - 15), min(map_obj.height, pos[1] + 16)):
        for x in range(max(0, pos[0] - 15), min(map_obj.width, pos[0] + 16)):
            if not bool(map_obj.destructible[y, x]):
                continue
            # 大圆石/陨石需要更高级镐子，先跳过
            name = ""
            payload = getattr(map_obj, "source_payload", {}) or {}
            loc_data = payload.get("location") if isinstance(payload.get("location"), dict) else payload
            for obj in (loc_data.get("objects") or []):
                try:
                    if int(obj.get("x")) == x and int(obj.get("y")) == y:
                        name = str(obj.get("name") or "")
                        break
                except (TypeError, ValueError):
                    continue
            if any(k in name for k in ("圆石", "Boulder", "meteorite", "Meteorite", "大石")):
                continue
            for dx, dy in ((0, 1), (0, -1), (1, 0), (-1, 0)):
                sx, sy = x + dx, y + dy
                if not (0 <= sx < map_obj.width and 0 <= sy < map_obj.height):
                    continue
                if bool(map_obj.passable[sy, sx]) and svc.plan_astar(map_obj, pos, (sx, sy),
                                                                    allow_destroy=True, max_break_cost=5):
                    best.append(((x, y), (sx, sy), name))
                    break
    if not best:
        print("[mine] 附近没有可挖目标")
        return False
    print(f"[mine] 候选 {len(best)} 个，先试最近的 {best[0]}")
    for rock, stand, name in best[:6]:
        ensure_free(rest)
        tool = MoveDecisionV3Service.tool_for_tile(map_obj, rock[0], rock[1])
        print(f"[mine] {loc} 目标 {rock}({name}) 工具={tool}，先走相邻格 {stand}")
        res = runner.walk(map_obj, stand, goal=stand, allow_destroy=True, max_break_cost=5)
        print(f"[mine] 走近 ok={res.get('ok')} steps={res.get('steps')} model_steps={res.get('model_steps')}")
        ensure_free(rest)
        try:
            ack = rest.command("use_tool", {"tool": tool, "x": rock[0], "y": rock[1], "times": 3}, timeout=300.0)
            ok, msg = bool(ack.get("ok")), str(ack.get("result") or "")
        except StardewRestError as exc:
            ok, msg = False, str(exc)
        print(f"[mine] use_tool({tool}) ok={ok} {msg[:110]}")
        if ok:
            return True
        if "不够坚硬" in msg or "无法敲开" in msg:
            print("[mine] 这块需要更高级镐子，换下一块")
            ensure_free(rest)
            continue
        return False
    print("[mine] 候选都挖不动")
    return False


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", choices=["walk", "track", "mine"], default=None)
    args = ap.parse_args()
    rest = StardewRestClient()
    try:
        ping = rest.ping()
    except StardewRestError:
        print("[init] REST 未就绪（游戏没开）")
        return 2
    if not ping.get("save"):
        print("[init] 未读档，正在加载", SAVE)
        rest.load(SAVE)
        if not ensure_ready(rest):
            print("[init] 读档超时")
            return 2
    else:
        print("[init] 已在档内：", ping.get("save"))
    print(f"[init] {where(rest)} {clock(rest)}")
    world = WorldData().load()
    svc = MoveDecisionV3Service(world, str(PLUGIN / "checkpoints" / "movedecision_v3" / "movedecision_2d.onnx"))
    if not svc.available:
        print("[init] ONNX 加载失败")
        return 2
    runner = MoveDecisionRunnerV3(rest, world, svc)
    results = {}
    if args.only in (None, "walk"):
        results["walk"] = do_walk(rest, svc, runner)
    if args.only in (None, "track"):
        results["track"] = do_track(rest, svc, runner)
    if args.only in (None, "mine"):
        results["mine"] = do_mine(rest, svc, runner)
    print("\n==== 结果 ====")
    for k, v in results.items():
        print(f"  {k}: {'PASS' if v else 'FAIL'}")
    return 0 if all(results.values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
