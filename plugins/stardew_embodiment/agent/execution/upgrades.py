# -*- coding: utf-8 -*-
"""升级类交互：背包、工具、农舍。

Mod 的 upgrade_tool/upgrade_house 会找店主柜台；本模块先用 MD 把人送到柜台前，
再发 Mod 工具，避免“禁止模组内部寻路”。背包升级是 SeedShop (7,18) 的 BuyBackpack Action。
"""
from __future__ import annotations

from typing import Any, Dict, Optional, Tuple

from ..rest_client import StardewRestClient, StardewRestError
from .exec_types import ExecResult, ProgressFn


def find_action_tile(rest: StardewRestClient, map_name: str, action: str) -> Optional[Tuple[int, int]]:
    try:
        payload = rest.location_cached(map_name, 10.0) or {}
    except StardewRestError:
        return None
    for t in payload.get("tile_properties") or []:
        props = t.get("props") or {}
        if str(props.get("Action") or "").strip() == action:
            try:
                return int(t.get("x")), int(t.get("y"))
            except (TypeError, ValueError):
                continue
    return None


def _goto_action(executor, rest: StardewRestClient, map_name: str, action: str,
                 result: ExecResult, progress: Optional[ProgressFn]) -> Optional[Tuple[int, int]]:
    if map_name != executor._map(executor._meta()):
        if not executor._travel(map_name, result, progress):
            return None
    tile = find_action_tile(rest, map_name, action)
    if tile is None:
        result.message = f"{map_name} 找不到 Action={action} 的柜台"
        return None
    stand = executor._adjacent_stand(map_name, tile)
    if stand is None:
        result.message = f"{map_name} 柜台 {tile} 旁边没有可站格"
        return None
    if not executor._walk_to(stand, result, progress):
        return None
    return tile


def buy_backpack(executor, rest: StardewRestClient, progress: Optional[ProgressFn] = None) -> ExecResult:
    result = ExecResult(mode="upgrade_backpack")
    tile = _goto_action(executor, rest, "SeedShop", "BuyBackpack", result, progress)
    if tile is None:
        return result
    ack = rest.command("interact", {"x": tile[0], "y": tile[1]}, timeout=60.0)
    result.steps += 1
    result.action = "buy_backpack"
    result.message = str(ack.get("result") or "")[:400]
    result.ok = bool(ack.get("ok"))
    if not result.ok:
        return result
    # 升级界面是选择题；选择“购买”，价钱由游戏判断，猜错/钱不够由结果告诉 LLM。
    try:
        meta = rest.state().get("meta") or {}
        menu = meta.get("menu") or {}
        opts = [str(x) for x in (menu.get("options") or [])]
        if opts:
            result.message = (result.message + "；对话框选项：" + " | ".join(opts))[:800]
        buy_idx = next((i for i, x in enumerate(opts) if "购买" in x or "升级" in x), -1)
        if buy_idx >= 0:
            purchase = rest.command("dialogue", {"choice": buy_idx}, timeout=60.0)
            result.steps += 1
            result.message = (result.message + "；" + str(purchase.get("result") or ""))[:500]
            result.ok = bool(purchase.get("ok"))
            result.needs_escalation = False
    except StardewRestError:
        pass
    return result


def upgrade_tool(executor, rest: StardewRestClient, tool: str,
                 progress: Optional[ProgressFn] = None) -> ExecResult:
    result = ExecResult(mode="upgrade_tool")
    tile = _goto_action(executor, rest, "Blacksmith", "Blacksmith", result, progress)
    if tile is None:
        return result
    args: Dict[str, Any] = {}
    if tool:
        args["tool"] = tool
    ack = rest.command("upgrade_tool", args, timeout=240.0)
    result.steps += 1
    result.action = "upgrade_tool"
    result.message = str(ack.get("result") or "")[:400]
    result.ok = bool(ack.get("ok"))
    return result


def upgrade_house(executor, rest: StardewRestClient,
                  progress: Optional[ProgressFn] = None) -> ExecResult:
    result = ExecResult(mode="upgrade_house")
    tile = _goto_action(executor, rest, "ScienceHouse", "Carpenter", result, progress)
    if tile is None:
        return result
    ack = rest.command("upgrade_house", {}, timeout=240.0)
    result.steps += 1
    result.action = "upgrade_house"
    result.message = str(ack.get("result") or "")[:400]
    result.ok = bool(ack.get("ok"))
    return result
