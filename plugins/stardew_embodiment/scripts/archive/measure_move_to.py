# -*- coding: utf-8 -*-
"""测 move_to 的每格耗时（验证共用 WalkPath 换成连续版后，所有走路工具都变流畅）。

    python scripts/measure_move_to.py --tiles 20
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

PLUGIN = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN))

from agent.rest_client import StardewRestClient, StardewRestError  # noqa: E402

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
        time.sleep(0.5)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tiles", type=int, default=20)
    args = ap.parse_args()
    rest = StardewRestClient()
    ping = rest.ping()
    if not ping.get("save"):
        rest.load(SAVE)
        if not ensure_ready(rest):
            print("[move_to] 读档超时")
            return 2
    ensure_free(rest)
    loc, pos = where(rest)
    if loc != "Farm":
        try:
            rest.command("travel_to", {"location": "Farm", "detour": True}, timeout=300.0)
        except StardewRestError as exc:
            print(f"[move_to] 去 Farm 失败 {exc}")
            return 2
        time.sleep(1.2)
        ensure_free(rest)
        loc, pos = where(rest)
    print(f"[move_to] {loc} {pos}，目标约 {args.tiles} 格外")
    for dy, dx in ((0, 1), (0, -1), (1, 0), (-1, 0)):
        target = (pos[0] + dx * args.tiles, pos[1] + dy * args.tiles)
        t0 = time.time()
        try:
            ack = rest.command("move_to", {"x": target[0], "y": target[1]}, timeout=180.0)
            ok, msg = bool(ack.get("ok")), str(ack.get("result") or "")
        except StardewRestError as exc:
            ok, msg = False, str(exc)
        el = time.time() - t0
        cur = where(rest)[1]
        walked = abs(cur[0] - pos[0]) + abs(cur[1] - pos[1])
        print(f"[move_to] -> {target} ok={ok} {el:.2f}s 实际走 {walked} 格 每格 {el/max(1,walked):.3f}s")
        print(f"[move_to] Mod: {msg[:100]}")
        if ok and walked >= args.tiles - 2:
            good = el / max(1, walked) < 0.35
            print(f"[move_to] {'流畅 PASS' if good else '偏慢 FAIL'}")
            return 0 if good else 1
    print("[move_to] 四个方向都没走成")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
