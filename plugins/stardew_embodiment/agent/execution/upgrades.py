"""升级类交互：背包、工具、农舍。"""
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
        closed = getattr(executor, "_shop_closed_reason", lambda _m: "")(map_name)
        if closed:
            result.message = closed
            return None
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

def upgrade_tool(executor, rest: StardewRestClient, tool: str,
                 progress: Optional[ProgressFn] = None) -> ExecResult:
    result = ExecResult(mode="upgrade_tool")
    tile = _goto_action(executor, rest, "Blacksmith", "Blacksmith", result, progress)
    if tile is None:
        result.needs_escalation = True
        result.escalation_reason = result.message or "找不到铁匠柜台"
        return result
    args: Dict[str, Any] = {}
    if tool:
        args["tool"] = tool
    ack = executor._command("upgrade_tool", args, timeout=240.0)
    result.steps += 1
    result.action = "upgrade_tool"
    result.message = str(ack.get("result") or "")[:400]
    result.ok = bool(ack.get("ok"))
    if not result.ok:
        result.needs_escalation = True
        result.escalation_reason = f"升级工具失败：{result.message[:300]}"
    return result

def upgrade_house(executor, rest: StardewRestClient,
                  progress: Optional[ProgressFn] = None) -> ExecResult:
    result = ExecResult(mode="upgrade_house")
    tile = _goto_action(executor, rest, "ScienceHouse", "Carpenter", result, progress)
    if tile is None:
        result.needs_escalation = True
        result.escalation_reason = result.message or "找不到木匠柜台"
        return result
    ack = executor._command("upgrade_house", {}, timeout=240.0)
    result.steps += 1
    result.action = "upgrade_house"
    result.message = str(ack.get("result") or "")[:400]
    result.ok = bool(ack.get("ok"))
    if not result.ok:
        result.needs_escalation = True
        result.escalation_reason = f"升级农舍失败：{result.message[:300]}"
    return result
