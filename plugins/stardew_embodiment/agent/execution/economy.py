"""经济类交互：买卖动物/出售的 MD 预定位与真实命令封装。"""
from __future__ import annotations

from typing import Any, Dict, Optional, Tuple

from ..rest_client import StardewRestClient, StardewRestError
from .exec_types import ExecResult, ProgressFn
from .upgrades import find_action_tile

def _goto_action(executor, rest: StardewRestClient, map_name: str, actions: Tuple[str, ...],
                 result: ExecResult, progress: Optional[ProgressFn] = None) -> Optional[Tuple[int, int]]:
    if map_name != executor._map(executor._meta()):
        if not executor._travel(map_name, result, progress):
            return None
    tile = None
    for action in actions:
        tile = find_action_tile(rest, map_name, action)
        if tile is not None:
            break
    if tile is None:
        result.message = f"{map_name} 找不到 {actions} 柜台"
        return None
    stand = executor._adjacent_stand(map_name, tile)
    if stand is None:
        result.message = f"{map_name} 柜台 {tile} 旁没有可站格"
        return None
    if not executor._walk_to(stand, result, progress):
        return None
    return tile

def buy_animal(executor, rest: StardewRestClient, animal: str = "",
               progress: Optional[ProgressFn] = None) -> ExecResult:
    result = ExecResult(mode="buy_animal")
    tile = _goto_action(executor, rest, "AnimalShop", ("AnimalShop", "Buy Animal", "Shop"),
                        result, progress)
    if tile is None:
        result.needs_escalation = True
        result.escalation_reason = result.message or "找不到买动物柜台"
        return result
    args: Dict[str, Any] = {}
    if animal:
        args["type"] = animal
    ack = executor._command("buy_animal", args, timeout=300.0)
    result.steps += 1
    result.action = "buy_animal"
    result.message = str(ack.get("result") or "")[:500]
    result.ok = bool(ack.get("ok"))
    if not result.ok:
        result.needs_escalation = True
        result.escalation_reason = f"买动物失败：{result.message[:300]}"
    return result

def sell_item(executor, rest: StardewRestClient, item: str,
              progress: Optional[ProgressFn] = None) -> ExecResult:
    result = ExecResult(mode="sell_item")
    if not item:
        result.message = "sell_item 缺少物品"
        result.needs_escalation = True
        result.escalation_reason = "sell_item 缺少物品"
        return result
    menu = (rest.state().get("meta") or {}).get("menu") or {}
    if menu.get("type") != "ShopMenu":
        result.needs_escalation = True
        result.escalation_reason = "当前不在 ShopMenu，无法出售；请先规划去商店，或改用 ship_all"
        result.message = result.escalation_reason
        return result
    ack = rest.command("sell", {"item": item}, timeout=120.0)
    result.steps += 1
    result.action = "sell"
    result.message = str(ack.get("result") or "")[:400]
    result.ok = bool(ack.get("ok"))
    if not result.ok:
        result.needs_escalation = True
        result.escalation_reason = f"出售 {item} 失败：{result.message[:160]}"
    return result
