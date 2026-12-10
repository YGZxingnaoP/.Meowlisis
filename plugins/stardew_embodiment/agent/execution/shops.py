"""商店服务：只把人送到柜台并打开菜单，买什么由主 LLM 的 UI 决策。"""
from __future__ import annotations

from typing import Dict, Optional, Tuple

from ..rest_client import StardewRestClient, StardewRestError
from .exec_types import ExecResult, ProgressFn

# 1.6.15 真实地图 tile_properties 的 Action；大小写不敏感精确匹配。
SHOP_ACTIONS: Dict[str, Dict[str, Tuple[str, ...]]] = {
    "SeedShop": {"general": ("Buy General",), "backpack": ("BuyBackpack",)},
    "Blacksmith": {"general": ("Blacksmith",)},
    "FishShop": {"general": ("Buy Fish",)},
    "AnimalShop": {"general": ("AnimalShop",)},
    "ScienceHouse": {"general": ("Carpenter",)},
    "Saloon": {"general": ("Saloon",)},
}

SKIP_PREFIXES = ("message", "letter", "npcmessage", "door", "warp", "dropbox")


def _tiles(rest: StardewRestClient, map_name: str):
    try:
        payload = rest.location_cached(map_name, 10.0) or {}
    except StardewRestError:
        return []
    return list(payload.get("tile_properties") or [])


def _action_of(tile) -> str:
    props = tile.get("props") or {}
    return str(props.get("Action") or props.get("TouchAction") or "").strip()


def find_shop_tile(rest: StardewRestClient, map_name: str,
                   counter: str = "general") -> Optional[Tuple[int, int]]:
    spec = SHOP_ACTIONS.get(map_name) or {}
    key = str(counter or "general").strip().lower()
    if key not in spec:
        return None
    wanted = spec[key]
    wanted_l = {w.lower() for w in wanted}
    for t in _tiles(rest, map_name):
        action = _action_of(t)
        low = action.lower()
        if not low or low.startswith(SKIP_PREFIXES):
            continue
        if low in wanted_l:
            try:
                return int(t.get("x")), int(t.get("y"))
            except (TypeError, ValueError):
                continue
    return None


def go_shop(executor, rest: StardewRestClient, shop: str,
            counter: str = "general", progress: Optional[ProgressFn] = None) -> ExecResult:
    result = ExecResult(mode="go_shop")
    map_name = str(shop or "").strip()
    if map_name not in SHOP_ACTIONS:
        result.ok = False
        result.needs_escalation = True
        result.escalation_reason = f"未知商店 {map_name!r}，可选：{', '.join(SHOP_ACTIONS)}"
        return result
    if map_name != executor._map(executor._meta()):
        closed = getattr(executor, "_shop_closed_reason", lambda _m: "")(map_name)
        if closed:
            result.ok = False
            result.needs_escalation = True
            result.message = closed
            result.escalation_reason = closed
            return result
        if not executor._travel(map_name, result, progress):
            return result
    counter = str(counter or "general").strip().lower()
    if counter not in SHOP_ACTIONS[map_name]:
        result.ok = False
        result.needs_escalation = True
        result.escalation_reason = (f"{map_name} 没有 counter={counter!r}；"
                                    f"可选 {sorted(SHOP_ACTIONS[map_name])}")
        return result
    tile = find_shop_tile(rest, map_name, counter)
    if tile is None:
        result.ok = False
        result.needs_escalation = True
        result.escalation_reason = (f"{map_name} 找不到柜台 {counter!r}；"
                                    f"真实 Action 表={SHOP_ACTIONS[map_name]}")
        return result
    stand = executor._adjacent_stand(map_name, tile)
    if stand is None:
        result.ok = False
        result.needs_escalation = True
        result.escalation_reason = f"{map_name} 柜台 {tile} 旁没有可站格"
        return result
    if not executor._walk_to(stand, result, progress):
        return result
    ack = executor._command("interact", {"x": tile[0], "y": tile[1]}, timeout=60.0)
    result.steps += 1
    result.action = "open_shop"
    result.ok = bool(ack.get("ok"))
    result.message = str(ack.get("result") or "")[:600]
    if not result.ok:
        result.needs_escalation = True
        result.escalation_reason = f"打开 {map_name} 柜台失败：{result.message[:300]}"
    return result
