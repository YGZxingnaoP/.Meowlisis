# -*- coding: utf-8 -*-
"""放置物品/家具：先找一个真实空的可站格，再发 Mod place_item。"""
from __future__ import annotations

from typing import Any, Dict, Optional, Tuple

from ..rest_client import StardewRestClient, StardewRestError
from .exec_types import ExecResult, ProgressFn


def _free_tile(executor, rest: StardewRestClient, map_name: str) -> Optional[Tuple[int, int]]:
    try:
        meta = executor._meta()
        pl = meta.get("player") or {}
        px, py = int(pl.get("tile_x") or 0), int(pl.get("tile_y") or 0)
        payload = rest.location_cached(map_name, 2.0) or {}
    except (StardewRestError, TypeError, ValueError):
        return None
    grid = payload.get("passability")
    blocked = set()
    for o in payload.get("objects") or []:
        try:
            blocked.add((int(o.get("x")), int(o.get("y"))))
        except (TypeError, ValueError):
            pass
    for dx, dy in ((0, 1), (-1, 0), (1, 0), (0, -1), (1, 1), (-1, 1), (1, -1), (-1, -1)):
        x, y = px + dx, py + dy
        if (x, y) in blocked:
            continue
        if grid is not None:
            try:
                cell = grid[y][x]
                ok = bool(cell.get("passable")) if isinstance(cell, dict) else bool(cell)
            except (IndexError, TypeError):
                ok = False
            if not ok:
                continue
        return x, y
    return None


def place_item(executor, rest: StardewRestClient, item: str,
               tile: Optional[Tuple[int, int]] = None,
               progress: Optional[ProgressFn] = None) -> ExecResult:
    result = ExecResult(mode="place_item")
    if not item:
        result.message = "place_item 缺少 item"
        return result
    try:
        map_name = executor._map(executor._meta())
    except StardewRestError as exc:
        result.message = str(exc)
        return result
    target = tile or _free_tile(executor, rest, map_name)
    if target is None:
        result.message = "身边没有可放置物品的空格"
        return result
    args: Dict[str, Any] = {"item": item, "x": int(target[0]), "y": int(target[1])}
    ack = rest.command("place_item", args, timeout=120.0)
    result.steps += 1
    result.action = "place_item"
    result.message = str(ack.get("result") or "")[:400]
    result.ok = bool(ack.get("ok"))
    return result
