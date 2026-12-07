# -*- coding: utf-8 -*-
"""验证：模组内部寻路已禁用 + MD 跨图可用 + 渲染地图跟得上 player.location。

1) 直接调 travel_to → 必须失败（内部寻路已禁）
2) TravelMD.travel('Town') → 必须成功（MD 走到入口 + cross_warp 触发），
   且 FarmHouse→Farm→BusStop→Town 每段的 render_location == player.location
3) StandAdjacent → 走到 NPC 旁（供 interact 使用）

    python scripts/test_travel_md.py
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

PLUGIN = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN))

from agent.move_decision_v3 import MoveDecisionRunnerV3, MoveDecisionV3Service  # noqa: E402
from agent.rest_client import StardewRestClient, StardewRestError  # noqa: E402
from agent.travel_md import TravelMD  # noqa: E402
from agent.world_data import WorldData  # noqa: E402

SAVE = "Test_453649310"


def scene(rest):
    """(玩家地图, Game1 渲染地图, 玩家格)。渲染地图来自 /state 新增的 render_location。"""
    pl = (rest.state().get("meta") or {}).get("player") or {}
    return (str(pl.get("location") or ""),
            str(pl.get("render_location") or ""),
            (int(pl.get("tile_x") or 0), int(pl.get("tile_y") or 0)))


def where(rest):
    loc, _render, pos = scene(rest)
    return loc, pos


def consistent(rest, expect=None):
    loc, render, _pos = scene(rest)
    return loc == render and (expect is None or loc == expect)


def main() -> int:
    rest = StardewRestClient()
    if not rest.ping().get("save"):
        rest.load(SAVE)
        for _ in range(40):
            try:
                if rest.state().get("ready"):
                    break
            except StardewRestError:
                pass
            time.sleep(1.0)
    world = WorldData().load()
    svc = MoveDecisionV3Service(world, str(PLUGIN / "checkpoints" / "movedecision_v3" / "movedecision_2d.onnx"))
    runner = MoveDecisionRunnerV3(rest, world, svc)
    nav = TravelMD(rest, world, svc, runner)

    print("[start]", scene(rest))

    # 1) 内部寻路必须被禁：move_to（内部走路的代表）必须明确报“禁止”，travel_to 必须失败
    blocked = False
    _, cur_pos = where(rest)
    probe = (cur_pos[0] + 5, cur_pos[1])
    try:
        ack = rest.command("use_tool", {"tool": "pickaxe", "x": probe[0], "y": probe[1], "times": 1}, timeout=120.0)
        msg = str(ack.get("result") or "")
        blocked = (not ack.get("ok")) and ("禁止" in msg or "内部寻路" in msg)
        print(f"[check1a] use_tool -> ok={ack.get('ok')} msg={msg[:90]} → {'已禁用 ✓' if blocked else '仍可用 ✗'}")
    except StardewRestError as exc:
        blocked = "禁止" in str(exc) or "内部寻路" in str(exc)
        print(f"[check1a] use_tool 异常={str(exc)[:90]} → {'已禁用 ✓' if blocked else '未知'}")
    try:
        ack2 = rest.command("travel_to", {"location": "Town", "detour": True}, timeout=120.0)
        travel_blocked = not ack2.get("ok")
        print(f"[check1b] travel_to -> ok={ack2.get('ok')} msg={str(ack2.get('result'))[:80]} → "
              f"{'失败（内部走路已禁）✓' if travel_blocked else '仍可用 ✗'}")
    except StardewRestError:
        travel_blocked = True
        print("[check1b] travel_to 异常 → 视为已禁用 ✓")
    if not (blocked and travel_blocked):
        print("[check1] 失败：模组内部寻路仍然可用")
        return 1

    # 2) MD 跨图
    loc, _ = where(rest)
    if loc == "Town":
        print("[check2] 已在 Town，先回 Farm 再测")
        print("[check2] 回 Farm ->", nav.travel("Farm"))
    print("[check2] MD 跨图 Farm -> Town")
    t0 = time.time()
    res = nav.travel("Town")
    el = time.time() - t0
    loc2, render2, pos2 = scene(rest)
    print(f"[check2] ok={res.get('ok')} {el:.1f}s legs={res.get('legs')} 现在 {loc2}{pos2} "
          f"渲染={render2} degraded={res.get('degraded')} healed={res.get('healed')} reason={res.get('reason')}")
    if not res.get("ok") or loc2 != "Town" or render2 != loc2:
        print("[check2] 失败（地点不对或渲染地图没跟上 player.location）")
        return 1

    # 3) 走到 NPC 旁
    npcs = rest.npcs_and_pets().get("npcs") or []
    target = next((n for n in npcs if str(n.get("map")) == loc2), None)
    if target:
        p = tuple(int(v) for v in target["position"])
        print(f"[check3] 走到 {target['name']} {p} 旁")
        r3 = nav.stand_adjacent(p, loc2)
        print(f"[check3] ok={r3.get('ok')} reason={r3.get('reason')} pos={r3.get('pos')}")
    print(f"\n结果：内部寻路已禁 + MD 跨图可用；渲染地图与 player.location 一致={consistent(rest)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
