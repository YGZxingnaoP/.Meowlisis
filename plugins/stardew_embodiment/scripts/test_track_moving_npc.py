# -*- coding: utf-8 -*-
"""追踪「会动的」NPC：先采样两次世界索引，确认位置变化，再 /track_npc 并核对贴身。

    python scripts/test_track_moving_npc.py
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

PLUGIN = Path(__file__).resolve().parents[1]
ROOT = PLUGIN.parents[1]
sys.path.insert(0, str(PLUGIN))

from agent.rest_client import StardewRestClient, StardewRestError  # noqa: E402


def where(rest):
    pl = (rest.state().get("meta") or {}).get("player") or {}
    return str(pl.get("location") or ""), (int(pl.get("tile_x") or 0), int(pl.get("tile_y") or 0))


def snapshot(rest):
    out = {}
    for n in (rest.npcs_and_pets().get("npcs") or []):
        out[str(n.get("name"))] = (str(n.get("map")), tuple(int(v) for v in (n.get("position") or [0, 0])))
    return out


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


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--wait", type=float, default=6.0)
    args = ap.parse_args()
    rest = StardewRestClient()
    ensure_free(rest)

    loc, pos = where(rest)
    print(f"[start] {loc} {pos}")
    a = snapshot(rest)
    time.sleep(args.wait)
    b = snapshot(rest)
    moving = []
    for name, (map_a, pa) in a.items():
        map_b, pb = b.get(name, (None, None))
        if map_b is None:
            continue
        if map_a != map_b or pa != pb:
            moving.append((name, map_b, pb, map_a, pa))
    print(f"[moving] {len(moving)} 个 NPC 在动：{[(m[0], m[1], m[3]) for m in moving][:6]}")

    # 优先同图、其次户外图（Town/Farm/Mountain/Beach/Forest/BusStop）
    outdoor = {"Town", "Farm", "Mountain", "Beach", "Forest", "BusStop", "Woods"}
    same = [m for m in moving if m[1] == loc]
    pick = same[0] if same else next((m for m in moving if m[1] in outdoor), None)
    if pick is None:
        pick = moving[0] if moving else None
    if pick is None:
        print("[track] 没有移动中的 NPC，跳过")
        return 1
    name, map_now, p_now, map_old, p_old = pick
    print(f"[target] {name} {map_old}{p_old} -> {map_now}{p_now}")

    if map_now != loc:
        try:
            ack = rest.command("travel_to", {"location": map_now, "detour": True}, timeout=300.0)
            print(f"[travel] ok={ack.get('ok')} {str(ack.get('result'))[:70]}")
        except StardewRestError as exc:
            print(f"[travel] {exc}")
    time.sleep(1.0)
    ensure_free(rest)
    loc2, pos2 = where(rest)
    print(f"[now] {loc2} {pos2}")

    before = snapshot(rest).get(name)
    t0 = time.time()
    try:
        ack = rest.track_npc(name, timeout=240.0)
        ok = bool(ack.get("ok"))
        msg = str(ack.get("result"))[:140]
    except StardewRestError as exc:
        ok, msg = False, str(exc)
    el = time.time() - t0
    after_npc = snapshot(rest).get(name)
    loc3, pos3 = where(rest)
    dist = None
    if after_npc:
        dist = abs(after_npc[1][0] - pos3[0]) + abs(after_npc[1][1] - pos3[1])
    moved_during = "yes" if before and after_npc and before[1] != after_npc[1] else "no"
    print(f"[track] ok={ok} {el:.1f}s 玩家 {loc3}{pos3} NPC {after_npc} 距离={dist} 期间NPC移动={moved_during}")
    print(f"[track] msg={msg}")
    return 0 if ok and dist is not None and dist <= 3 else 1


if __name__ == "__main__":
    raise SystemExit(main())
