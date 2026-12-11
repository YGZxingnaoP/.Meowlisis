from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Tuple

from ..control.ctl_ui import _clean_ui_history_text
from ..rest_client import StardewRestClient
from ..social.mp_sync import get_mp_sync
from .economy import buy_animal
from .exec_types import ExecResult, ProgressFn
from .place import place_item
from .shops import go_shop
from .upgrades import _goto_action, upgrade_house, upgrade_tool


def _strip_stack_suffix(label: str) -> str:
    return re.sub(r"\s*[xX×*]\s*\d+$", "", str(label or "").strip())


def _normalize_item_query(items: Any) -> str:
    """兼容字符串或列表参数（如 ["木材x20", "防风草种子"]），剥离数量后缀并拼成 C# ItemFilter 逗号串。"""
    if isinstance(items, (list, tuple)):
        raw_parts = [str(x).strip() for x in items if str(x).strip()]
    else:
        raw_parts = [p.strip() for p in re.split(r"[,，、;；]+", str(items or "")) if p.strip()]
    cleaned = [_strip_stack_suffix(p) for p in raw_parts]
    cleaned = [p for p in cleaned if p]
    return ",".join(dict.fromkeys(cleaned))


def _chest_has_match(chest: Dict[str, Any], query: str) -> bool:
    if not query or query.lower() in ("all", "全部"):
        return bool(chest.get("items"))
    tokens = [p.strip().lower() for p in re.split(r"[,，、;；]+", query) if p.strip()]
    if not tokens:
        return bool(chest.get("items"))
    for raw_it in chest.get("items") or []:
        nm = _strip_stack_suffix(str(raw_it)).lower()
        if any(tok in nm for tok in tokens):
            return True
    return False


def _chest_can_stack(chest: Dict[str, Any], query: str, meta: Dict[str, Any]) -> bool:
    """满格箱子若已装有同类可堆叠物品，星露谷仍允许继续叠放（最高 999）。"""
    chest_names = [
        _strip_stack_suffix(str(raw_it)).lower()
        for raw_it in (chest.get("items") or [])
        if str(raw_it).strip()
    ]
    if not chest_names:
        return False
    if query and query.lower() not in ("all", "全部"):
        tokens = [p.strip().lower() for p in re.split(r"[,，、;；]+", query) if p.strip()]
        return any(any(tok in nm for nm in chest_names) for tok in tokens)
    bag_names = [
        str(i.get("name") or "").strip().lower()
        for i in (meta.get("inventory") or [])
        if not i.get("is_tool") and int(i.get("count") or 0) > 0 and i.get("name")
    ]
    if not bag_names:
        return False
    chest_set = set(chest_names)
    return any(nm in chest_set for nm in bag_names)


def _pick_chest_target(
    executor, rest: StardewRestClient, items_query: str = "", for_take: bool = False,
) -> Tuple[Optional[str], Optional[Tuple[int, int]], str]:
    """跨当前图 / 农场 / 自己小屋 / 主居家定位最合适的箱子；取物优先找真装着目标物品的箱子。"""
    meta = rest.state().get("meta") or {}
    cur = str((meta.get("player") or {}).get("location") or "")
    mp = get_mp_sync()
    own_home = mp.home_map if (mp.active and mp.home_map) else "FarmHouse"
    chests = [c for c in (meta.get("chests") or []) if isinstance(c, dict) and c.get("map")]

    def _map_rank(m: str) -> int:
        if m == cur:
            return 0
        if m == "Farm":
            return 1
        if m == own_home:
            return 2
        if m == "FarmHouse":
            return 3
        return 4

    if chests:
        chests.sort(key=lambda c: _map_rank(str(c.get("map") or "")))
        if for_take:
            matched = [c for c in chests if _chest_has_match(c, items_query)]
            if matched:
                c = matched[0]
                return str(c["map"]), (int(c.get("x") or 0), int(c.get("y") or 0)), ""
            summary = "；".join(
                f"{c.get('map')}({c.get('x')},{c.get('y')}):{'、'.join((c.get('items') or [])[:8]) or '空'}"
                for c in chests[:4]
            )
            want = items_query or "物品"
            return None, None, f"所有箱子里都没有匹配「{want}」的物品（现有箱子：{summary}）"
        space = [c for c in chests if int(c.get("used") or 0) < max(1, int(c.get("capacity") or 36))]
        if space:
            chosen = space[0]
            return str(chosen["map"]), (int(chosen.get("x") or 0), int(chosen.get("y") or 0)), ""
        stackable = [c for c in chests if _chest_can_stack(c, items_query, meta)]
        if stackable:
            chosen = stackable[0]
            return str(chosen["map"]), (int(chosen.get("x") or 0), int(chosen.get("y") or 0)), ""
        return None, None, "所有箱子都已满且没有可堆叠的同类物品，请先制作新箱子或改出货"

    # 兼容旧版未上报 meta.chests 的环境/单测：回退逐图扫对象表
    candidates: List[str] = []
    for m in (cur, "Farm", own_home, "FarmHouse"):
        if m and m not in candidates:
            candidates.append(m)
    for m in candidates:
        tile = executor._find_chest(m)
        if tile is not None:
            return m, tile, ""
    return None, None, "当前地图、农场和小屋里都没有找到箱子"


def _walk_adjacent_to_tile(executor, map_name: str, tile: Tuple[int, int],
                           res: ExecResult, progress: Optional[ProgressFn]) -> bool:
    me = executor._pos(executor._meta())
    if abs(me[0] - tile[0]) + abs(me[1] - tile[1]) <= 1 and me != tile:
        return True
    stands_fn = getattr(executor, "_adjacent_stands", None)
    if callable(stands_fn):
        stands = list(stands_fn(map_name, tile))
    else:
        one = executor._adjacent_stand(map_name, tile)
        stands = [one] if one is not None else []
    if not stands:
        res.message = f"箱子 {tile} 周围没有可站立的相邻格"
        return False
    for stand in stands[:4]:
        if executor._walk_to(stand, res, progress):
            return True
    return False


def _fail(res: ExecResult, reason: str) -> ExecResult:
    res.ok = False
    res.needs_escalation = True
    res.message = reason[:400]
    res.escalation_reason = reason[:300]
    return res


def _run(executor, mode: str, tool: str, args: Dict[str, Any], timeout: float = 240.0) -> ExecResult:
    res = ExecResult(mode=mode, action=tool)
    ack = executor._command(tool, args, timeout=timeout)
    res.steps += 1
    res.ok = bool(ack.get("ok"))
    res.message = str(ack.get("result") or "")[:500]
    if not res.ok:
        res.needs_escalation = True
        res.escalation_reason = f"{tool} 失败：{res.message[:260]}"
    return res


def take_items(executor, rest: StardewRestClient, items: Any = "",
               progress: Optional[ProgressFn] = None) -> ExecResult:
    res = ExecResult(mode="take_items", action="take_items")
    query = _normalize_item_query(items)
    chest_map, chest, err = _pick_chest_target(executor, rest, items_query=query, for_take=True)
    if chest is None or not chest_map:
        return _fail(res, err or "没有找到可取物的箱子")
    cur = executor._map(executor._meta())
    if chest_map != cur:
        try:
            moved_ok = executor._travel(chest_map, res, progress, exact_map=True)
        except TypeError:
            moved_ok = executor._travel(chest_map, res, progress)
        if not moved_ok:
            return _fail(res, res.message or f"前往 {chest_map} 找箱子失败")
    if not _walk_adjacent_to_tile(executor, chest_map, chest, res, progress):
        return _fail(res, res.message or f"走不到箱子 {chest}")
    args: Dict[str, Any] = {"x": int(chest[0]), "y": int(chest[1])}
    if query:
        args["items"] = query
    return _run(executor, "take_items", "take_items", args, timeout=180.0)


def store_items(executor, rest: StardewRestClient, items: Any = "",
                progress: Optional[ProgressFn] = None) -> ExecResult:
    res = ExecResult(mode="store_items", action="store_items")
    query = _normalize_item_query(items)
    chest_map, chest, err = _pick_chest_target(executor, rest, items_query=query, for_take=False)
    if chest is None or not chest_map:
        return _fail(res, err or "没有找到可存物的箱子")
    cur = executor._map(executor._meta())
    if chest_map != cur:
        try:
            moved_ok = executor._travel(chest_map, res, progress, exact_map=True)
        except TypeError:
            moved_ok = executor._travel(chest_map, res, progress)
        if not moved_ok:
            return _fail(res, res.message or f"前往 {chest_map} 找箱子失败")
    if not _walk_adjacent_to_tile(executor, chest_map, chest, res, progress):
        return _fail(res, res.message or f"走不到箱子 {chest}")
    args: Dict[str, Any] = {"x": int(chest[0]), "y": int(chest[1])}
    if query:
        args["items"] = query
    return _run(executor, "store_items", "store_items", args, timeout=180.0)


def tidy_backpack(executor, rest: StardewRestClient,
                  progress: Optional[ProgressFn] = None) -> ExecResult:
    """一键把背包杂物整理进箱子（自动跨图找有空位的箱子）。"""
    res = ExecResult(mode="tidy_backpack", action="tidy_backpack")
    chest_map, chest, err = _pick_chest_target(executor, rest, items_query="", for_take=False)
    if chest is None or not chest_map:
        return _fail(res, err or "没有找到可用于整理背包的箱子")
    cur = executor._map(executor._meta())
    if chest_map != cur:
        try:
            moved_ok = executor._travel(chest_map, res, progress, exact_map=True)
        except TypeError:
            moved_ok = executor._travel(chest_map, res, progress)
        if not moved_ok:
            return _fail(res, res.message or f"前往 {chest_map} 找箱子失败")
    if not _walk_adjacent_to_tile(executor, chest_map, chest, res, progress):
        return _fail(res, res.message or f"走不到箱子 {chest}")
    return _run(executor, "tidy_backpack", "tidy_backpack",
                {"x": int(chest[0]), "y": int(chest[1])}, timeout=180.0)


def craft_item(executor, recipe: str, count: int = 1) -> ExecResult:
    if not recipe:
        return _fail(ExecResult(mode="craft"), "craft 缺少 recipe")
    res = _run(executor, "craft", "craft", {"recipe": recipe, "count": max(1, int(count or 1))}, timeout=60.0)
    if not res.ok:
        # 剥离 C# 面向旧 MCP 附带的冗长“背包满了处理顺序”提示，保留清爽的材料/配方原因
        for attr in ("message", "escalation_reason"):
            val = str(getattr(res, attr, "") or "")
            if "背包满了的处理顺序" in val:
                setattr(res, attr, val.split("背包满了的处理顺序", 1)[0].strip())
    return res


def cook_dish(executor, recipe: str = "", count: int = 1,
              progress: Optional[ProgressFn] = None) -> ExecResult:
    res = ExecResult(mode="cook", action="cook")
    if executor._map(executor._meta()) != "FarmHouse":
        if not executor._travel("FarmHouse", res, progress):
            return _fail(res, res.message or "回农舍厨房失败")
    args: Dict[str, Any] = {"count": max(1, int(count or 1))}
    if recipe:
        args["recipe"] = recipe
    return _run(executor, "cook", "cook", args, timeout=120.0)


def build_structure(executor, rest: StardewRestClient, building: str = "",
                    progress: Optional[ProgressFn] = None) -> ExecResult:
    res = ExecResult(mode="build", action="build")
    tile = _goto_action(executor, rest, "ScienceHouse", "Carpenter", res, progress)
    if tile is None:
        return _fail(res, res.message or "找不到木匠柜台")
    args: Dict[str, Any] = {}
    if building:
        args["building"] = building
    return _run(executor, "build", "build", args, timeout=300.0)


def care_animals(executor, door: str = "", progress: Optional[ProgressFn] = None) -> ExecResult:
    res = ExecResult(mode="care_animals", action="care_animals")
    if executor._map(executor._meta()) != "Farm":
        if not executor._travel("Farm", res, progress):
            return _fail(res, res.message or "去农场照料动物失败")
    args: Dict[str, Any] = {}
    if door in ("open", "close"):
        args["door"] = door
    return _run(executor, "care_animals", "care_animals", args, timeout=600.0)


def give_gift(executor, npc: str, item: str, progress: Optional[ProgressFn] = None) -> ExecResult:
    res = ExecResult(mode="give_gift", action="give_gift")
    if not npc or not item:
        return _fail(res, "give_gift 需要 npc 和 item")
    if not executor._track("npc", npc, res, progress):
        return _fail(res, f"没找到或追不到 {npc}")
    return _run(executor, "give_gift", "give_gift", {"npc": npc, "item": item}, timeout=240.0)


def gift_info(executor, npc: str) -> ExecResult:
    if not npc:
        return _fail(ExecResult(mode="gift_info"), "gift_info 缺少 npc")
    return _run(executor, "gift_info", "gift_info", {"npc": npc}, timeout=30.0)


def eat_food(executor, item: str) -> ExecResult:
    if not item:
        return _fail(ExecResult(mode="eat"), "eat 缺少 item")
    return _run(executor, "eat", "eat", {"item": item}, timeout=60.0)


def donate_museum(executor, progress: Optional[ProgressFn] = None) -> ExecResult:
    res = ExecResult(mode="donate_museum", action="donate_museum")
    if executor._map(executor._meta()) != "ArchaeologyHouse":
        if not executor._travel("ArchaeologyHouse", res, progress):
            return _fail(res, res.message or "去博物馆失败")
    return _run(executor, "donate_museum", "donate_museum", {}, timeout=240.0)


def donate_bundles(executor, check_only: bool = False,
                   progress: Optional[ProgressFn] = None) -> ExecResult:
    if check_only:
        return _run(executor, "bundle_info", "bundle_info", {"all": False}, timeout=30.0)
    res = ExecResult(mode="donate_bundles", action="donate_bundles")
    if executor._map(executor._meta()) != "CommunityCenter":
        if not executor._travel("CommunityCenter", res, progress):
            return _fail(res, res.message or "去社区中心失败")
    return _run(executor, "donate_bundles", "donate_bundles", {}, timeout=600.0)


def crack_geodes(executor, rest: StardewRestClient, item: str = "", count: int = 0,
                 progress: Optional[ProgressFn] = None) -> ExecResult:
    res = ExecResult(mode="crack_geodes", action="crack_geodes")
    tile = _goto_action(executor, rest, "Blacksmith", "Blacksmith", res, progress)
    if tile is None:
        return _fail(res, res.message or "找不到铁匠铺柜台")
    args: Dict[str, Any] = {}
    if item:
        args["item"] = item
    if count > 0:
        args["count"] = int(count)
    return _run(executor, "crack_geodes", "crack_geodes", args, timeout=240.0)


def quest_board(executor, accept: bool = False, progress: Optional[ProgressFn] = None) -> ExecResult:
    res = ExecResult(mode="quest_board", action="quest_board")
    if executor._map(executor._meta()) != "Town":
        if not executor._travel("Town", res, progress):
            return _fail(res, res.message or "去镇上告示板失败")
    return _run(executor, "quest_board", "quest_board", {"accept": bool(accept)}, timeout=180.0)


def check_crab_pots(executor, location: str = "") -> ExecResult:
    args: Dict[str, Any] = {"location": location} if location else {}
    return _run(executor, "check_crab_pots", "check_crab_pots", args, timeout=240.0)


def ship_items(executor, rest: StardewRestClient, items: Any,
               progress: Optional[ProgressFn] = None) -> ExecResult:
    moved = ExecResult(mode="ship_items", action="ship_items")
    if isinstance(items, str):
        raw = [_strip_stack_suffix(p) for p in items.replace("，", ",").replace("、", ",").replace("；", ",").split(",") if p.strip()]
    elif isinstance(items, (list, tuple)):
        raw = [_strip_stack_suffix(str(x)) for x in items if str(x).strip()]
    else:
        raw = []
    raw = [r for r in raw if r]
    if not raw:
        return _fail(moved, "ship_items 缺少要出货的物品列表 items")
    if not executor._ensure_at_shipping_bin(moved, progress):
        return _fail(moved, moved.message or "走不到农场发货箱")
    meta_now = rest.state().get("meta") or {}
    bag_names = list(dict.fromkeys(
        str(i.get("name")) for i in (meta_now.get("inventory") or [])
        if not i.get("is_tool") and int(i.get("count") or 0) > 0 and i.get("name")
    ))
    # 先精确匹配，再允许长度≥2 的子串；避免"石"误命中"石头/石英"导致误发货
    targets = list(dict.fromkeys(n for n in bag_names if n in raw))
    if not targets:
        targets = list(dict.fromkeys(
            n for n in bag_names if any(len(q) >= 2 and q in n for q in raw)
        ))
    if not targets:
        return _fail(moved, f"背包里没有匹配 {raw} 的可出货物品（现有：{bag_names[:16]}）")
    failed = []
    shipped = 0
    for name in targets:
        a = executor._command("ship_items", {"item": name}, timeout=300.0)
        moved.steps += 1
        if progress:
            progress(f"发货 {name}：{str(a.get('result'))[:80]}")
        if a.get("ok"):
            shipped += 1
        else:
            failed.append(f"{name}:{str(a.get('result') or a.get('error') or '')[:80]}")
    if failed:
        return _fail(moved, f"已放进 {shipped}/{len(targets)} 种；失败：" + "；".join(failed))
    moved.ok = True
    moved.message = f"已把 {', '.join(targets)} 放进发货箱"
    return moved


def ship_all(executor, rest: StardewRestClient, progress: Optional[ProgressFn] = None) -> ExecResult:
    moved = ExecResult(mode="ship_all", action="ship_items")
    if not executor._ensure_at_shipping_bin(moved, progress):
        return _fail(moved, moved.message or "走不到农场发货箱")
    meta_now = rest.state().get("meta") or {}
    names = list(dict.fromkeys(
        str(i.get("name")) for i in (meta_now.get("inventory") or [])
        if not i.get("is_tool") and int(i.get("count") or 0) > 0 and i.get("name")
    ))
    if not names:
        return _fail(moved, "背包里没有可出货的非工具物品")
    failed = []
    for name in names:
        a = executor._command("ship_items", {"item": name}, timeout=300.0)
        moved.steps += 1
        if not a.get("ok"):
            failed.append(f"{name}:{str(a.get('result') or a.get('error') or '')[:80]}")
    if failed:
        return _fail(moved, "部分物品未能放进发货箱：" + "；".join(failed))
    moved.ok = True
    moved.message = f"已把 {len(names)} 种非工具物品放进发货箱：{'、'.join(names)}"
    return moved


def festival_action(executor, rest: Optional[StardewRestClient] = None,
                    action: str = "enter", progress: Optional[ProgressFn] = None) -> ExecResult:
    act = str(action or "enter").strip().lower()
    if act not in ("enter", "greet", "start", "leave", "grange"):
        return _fail(ExecResult(mode="festival"), f"非法 festival action: {act!r}")
    if act == "enter" and rest is not None:
        try:
            meta = rest.state().get("meta") or {}
        except Exception:
            meta = {}
        game = meta.get("game") or {}
        if not game.get("festival"):
            info = game.get("festival_info") or {}
            if isinstance(info, dict) and info.get("location"):
                if info.get("open") is False:
                    st = int(info.get("start") or 0)
                    ed = int(info.get("end") or 0)
                    return _fail(
                        ExecResult(mode="festival", action="festival"),
                        f"{info.get('name') or '节日'} 开放时间 {st // 100:02d}:{st % 100:02d}-{ed // 100:02d}:{ed % 100:02d}，当前未到入场时间",
                    )
                dest = str(info.get("location") or "")
                cur = str((meta.get("player") or {}).get("location") or "")
                if dest and cur != dest:
                    moved = ExecResult(mode="festival", action="festival")
                    ok = executor._travel(dest, moved, progress)
                    try:
                        after_meta = rest.state().get("meta") or {}
                    except Exception:
                        after_meta = {}
                    after_loc = str((after_meta.get("player") or {}).get("location") or "")
                    in_fest = bool((after_meta.get("game") or {}).get("festival")) or after_loc == "Temp"
                    if not ok and not in_fest and after_loc != dest:
                        return _fail(moved, moved.message or f"前往节日地图 {dest} 失败")
    res = _run(executor, "festival", "festival", {"action": act}, timeout=620.0)
    if res.message:
        res.message = _clean_ui_history_text(res.message)[:500]
    return res


def fight_monsters(executor, radius: int = 8, max_seconds: int = 20) -> ExecResult:
    """专项战斗能力：主 LLM/MineTask 之外的矿洞自卫。"""
    radius = max(2, min(40, int(radius or 8)))
    seconds = max(2, min(120, int(max_seconds or 20)))
    return _run(executor, "fight", "fight",
                {"radius": radius, "min_health_percent": 40, "max_seconds": seconds},
                timeout=float(seconds) + 30.0)


def run_service(cap: str, params: Dict[str, Any], executor, rest: StardewRestClient,
                world: Any, progress: Optional[ProgressFn] = None) -> ExecResult:
    c = str(cap or "").strip()
    if c.startswith("mp_"):
        from ..social.mp_services import run_mp_service

        return run_mp_service(c, params, executor, rest, world, progress)
    if c == "fight":
        return fight_monsters(executor, int(params.get("radius") or 8),
                              int(params.get("max_seconds") or 20))
    if c == "craft":
        return craft_item(executor, str(params.get("recipe") or params.get("item") or ""), int(params.get("count") or 1))
    if c == "cook":
        return cook_dish(executor, str(params.get("recipe") or ""), int(params.get("count") or 1), progress)
    if c == "eat":
        return eat_food(executor, str(params.get("item") or ""))
    if c == "take_items":
        return take_items(executor, rest, params.get("items") or params.get("item") or "", progress)
    if c == "store_items":
        return store_items(executor, rest, params.get("items") or params.get("item") or "", progress)
    if c == "tidy_backpack":
        return tidy_backpack(executor, rest, progress)
    if c == "build":
        return build_structure(executor, rest, str(params.get("building") or ""), progress)
    if c == "upgrade_house":
        return upgrade_house(executor, rest, progress)
    if c == "upgrade_tool":
        return upgrade_tool(executor, rest, str(params.get("tool") or ""), progress)
    if c == "buy_animal":
        return buy_animal(executor, rest, str(params.get("animal") or ""), progress)
    if c == "care_animals":
        return care_animals(executor, str(params.get("door") or ""), progress)
    if c == "place_item":
        tile = params.get("tile")
        target = (int(tile[0]), int(tile[1])) if isinstance(tile, (list, tuple)) and len(tile) >= 2 else None
        return place_item(executor, rest, str(params.get("item") or ""), target, progress)
    if c == "give_gift":
        return give_gift(executor, str(params.get("npc") or ""), str(params.get("item") or ""), progress)
    if c == "gift_info":
        return gift_info(executor, str(params.get("npc") or ""))
    if c == "donate_museum":
        return donate_museum(executor, progress)
    if c == "donate_bundles":
        return donate_bundles(executor, bool(params.get("check_only")), progress)
    if c == "crack_geodes":
        return crack_geodes(executor, rest, str(params.get("item") or ""), int(params.get("count") or 0), progress)
    if c == "quest_board":
        return quest_board(executor, bool(params.get("accept")), progress)
    if c == "check_crab_pots":
        return check_crab_pots(executor, str(params.get("location") or ""))
    if c == "ship_items":
        return ship_items(executor, rest, params.get("items") or params.get("item"), progress)
    if c == "ship_all":
        return ship_all(executor, rest, progress)
    if c in ("festival_action", "festival", "festival_join"):
        return festival_action(executor, rest, str(params.get("action") or "enter"), progress)
    if c == "leave_mine":
        return _run(executor, "leave_mine", "leave_mine", {}, timeout=300.0)
    if c == "go_shop":
        return go_shop(executor, rest, str(params.get("shop") or params.get("where") or ""),
                       str(params.get("counter") or "general"), progress)
    if c == "go_map":
        dest = str(params.get("map") or params.get("where") or "").strip()
        res = ExecResult(mode="go_map", action="go_map")
        if not dest or dest.startswith("level_") or (world is not None and not world.has_map(dest)):
            return _fail(res, f"go_map 目标 {dest!r} 不是真实游戏地图")
        ok = executor._travel(dest, res, progress)
        res.ok = bool(ok)
        res.message = f"已到达 {dest}" if ok else (res.message or f"走不到 {dest}")
        if not ok:
            return _fail(res, res.message)
        return res
    return _fail(ExecResult(mode=c), f"未知/已删除的 capability：{c!r}")
