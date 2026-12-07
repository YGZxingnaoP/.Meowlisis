# -*- coding: utf-8 -*-
"""确定性四态接地 resolve_reference（训练 gold 与运行时兜底共用同一套真值口径）。"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from ..schemas_v2 import ArrivalActionSpec, DestinationSpec, SearchCandidate, WTOutputV2
from .wt_schema import _clock_int


def _tool_set(ctx: Dict[str, Any]) -> set:
    raw = ctx.get("inventory_tools") or []
    tools = {str(t).lower() for t in raw}
    if ctx.get("has_rod"):
        tools.add("fishing_rod")
    return tools


def _has_rod(ctx: Dict[str, Any]) -> bool:
    if ctx.get("has_rod") is not None:
        return bool(ctx.get("has_rod"))
    return any("rod" in t or "鱼竿" in t for t in _tool_set(ctx))


# =====================================================================================
# 确定性四态接地（训练 gold 与运行时兜底共用同一套真值口径）
# =====================================================================================
def _out(
    cur_map: str,
    mode: str,
    intent_type: str,
    target: str,
    summary: str,
    dest: DestinationSpec,
    strategy: str,
    owner: str = "local_primitive",
    primitive: str = "none",
    args: Optional[Dict[str, Any]] = None,
    repeat: int = 1,
    escalation_reason: str = "",
    needs_escalation: bool = False,
    notes: Optional[List[str]] = None,
    relevant: Optional[List[Dict[str, Any]]] = None,
    dynamic: Optional[List[Dict[str, Any]]] = None,
    obstacles: int = 0,
) -> WTOutputV2:
    return WTOutputV2(
        schema_version=2,
        map=cur_map,
        destination_resolution_mode=mode,  # type: ignore[arg-type]
        semantic_intent={"intent_type": intent_type, "target": target, "summary": summary},
        destination=dest,
        move_strategy=strategy,  # type: ignore[arg-type]
        arrival_action=ArrivalActionSpec(
            execution_owner=owner,  # type: ignore[arg-type]
            primitive_cmd=primitive,
            primitive_args=dict(args or {}),
            repeat_budget=repeat,
            escalation_reason=escalation_reason,
        ),
        relevant_objects=list(relevant or []),
        dynamic_entities_summary=list(dynamic or []),
        environment_summary={
            "nearby_obstacles": int(obstacles),
            "target_accessibility": "unknown",
            "notes": list(notes or [])[:4],
        },
        needs_escalation={"required": bool(needs_escalation), "reason": escalation_reason if needs_escalation else ""},
    )


def resolve_reference(wt_input: Dict[str, Any]) -> WTOutputV2:
    """完全确定性的四态接地：只读 wt_input 里的真实索引，不访问网络/文件。"""
    step = wt_input.get("macro_step") or {}
    ctx = wt_input.get("player_context") or {}
    brief = wt_input.get("world_index_brief") or {}
    snap = wt_input.get("local_snapshot") or {}
    cur = str(ctx.get("map") or brief.get("current_map") or "")
    clock = _clock_int(ctx.get("clock"))
    weather = str(ctx.get("weather") or "")
    intent = str(step.get("intent_text") or "")
    hint = step.get("target_hint") or {}
    kind = str(hint.get("kind") or "")
    name = str(hint.get("name") or "")
    local_objs = list(snap.get("objects") or [])
    local_ents = list(snap.get("dynamic_entities") or [])
    obstacles = len(local_objs)
    money = ctx.get("money")
    location_hint = str(hint.get("location_hint") or "unknown")
    reachable_now = set(brief.get("reachable_maps") or {}) | {cur}

    # ---- 0. 硬前提：编造地点 / 宵禁 / 背包满 / 危险 / 复杂界面 ----
    # 回家/睡觉是保命动作：location_hint 写 Farm/FarmHouse 都允许，由 home 分支统一接地。
    if (location_hint not in ("", "unknown")
            and location_hint not in reachable_now
            and kind != "home"
            and str(step.get("goal_type") or "") != "return_and_rest"):
        return _out(cur, "escalate_to_main_llm", str(step.get("goal_type") or "unknown"), name or location_hint, intent,
                    DestinationSpec(map_name=cur, area_type="fabricated_location_hint"), "none",
                    "escalate_main_llm", "none",
                    escalation_reason=f"location_hint 指向不存在/不可达的地点 {location_hint!r}，主 LLM 需要澄清",
                    needs_escalation=True, notes=["fabricated_location_hint"], obstacles=obstacles)
    if clock >= 2400 or clock < 500:
        return _out(cur, "escalate_to_main_llm", str(step.get("goal_type") or "unknown"), name or kind, intent,
                    DestinationSpec(map_name=cur, area_type="too_late"), "none",
                    "escalate_main_llm", "none",
                    escalation_reason=f"已经 {clock:04d}，再做事会晕倒（2 点前必须睡觉），主 LLM 应先安排回家",
                    needs_escalation=True, notes=["past_midnight"], obstacles=obstacles)
    if ctx.get("free_slots") is not None and int(ctx.get("free_slots")) <= 0:
        return _out(cur, "escalate_to_main_llm", str(step.get("goal_type") or "unknown"), name or kind, intent,
                    DestinationSpec(map_name=cur, area_type="inventory_full"), "none",
                    "escalate_main_llm", "none",
                    escalation_reason="背包已经满了，再采集/钓鱼/收获都会掉地上，需要主 LLM 先决定整理还是出货",
                    needs_escalation=True, notes=["inventory_full"], obstacles=obstacles)
    if ctx.get("health") is not None and ctx.get("max_health"):
        if int(ctx.get("health")) <= max(1, int(ctx.get("max_health"))) * 0.25:
            return _out(cur, "escalate_to_main_llm", str(step.get("goal_type") or "unknown"), name or kind, intent,
                        DestinationSpec(map_name=cur, area_type="health_critical"), "none",
                        "escalate_main_llm", "none",
                        escalation_reason=f"血量只剩 {ctx.get('health')}，继续干活可能被打死，必须交主 LLM 决定补血/撤退",
                        needs_escalation=True, notes=["health_critical"], obstacles=obstacles)
    menu_type = str(ctx.get("menu") or "")
    if menu_type:
        return _out(cur, "escalate_to_main_llm", "complex_ui", menu_type, intent,
                    DestinationSpec(map_name=cur, area_type="complex_ui"), "none",
                    "escalate_main_llm", "none",
                    escalation_reason=f"当前处于复杂界面 {menu_type}，必须由主 LLM 用交互工具决策",
                    needs_escalation=True, notes=[f"menu:{menu_type}"], obstacles=obstacles)
    # 取名/命名必然走 NamingMenu，本地层绝不擅自填名字
    if any(k in intent for k in ("取名", "起名", "命名", "名字")):
        return _out(cur, "escalate_to_main_llm", "naming", name or kind, intent,
                    DestinationSpec(map_name=cur, area_type="naming_menu"), "none",
                    "escalate_main_llm", "none",
                    escalation_reason="给宠物/孩子取名必须由主 LLM 结合人格决定，本地层只负责把角色带到宠物身边",
                    needs_escalation=True, notes=["naming_requires_main_llm"], obstacles=obstacles)

    def reached_owner_is_complex(cmd: str) -> str:
        return "local_primitive"

    # ---- 1. 灌水壶 / 岸边 ----
    if kind == "water_shore" and any(k in intent for k in (
            "灌水", "灌满", "装水", "补水", "水壶", "喷壶", "refill", "watering can", "water can")):
        return _out(cur, "exact_local_entity", "refill_can", "water_shore", intent,
                    DestinationSpec(map_name=cur, area_type="water_shore"),
                    "none", "local_primitive", "refill_can", {},
                    notes=["refill_watering_can_not_fishing"], obstacles=obstacles)

    # ---- 1. 钓鱼 / 岸边 ----
    if kind == "water_shore":
        if not _has_rod(ctx):
            return _out(cur, "escalate_to_main_llm", "fishing", "fishable_shore", intent,
                        DestinationSpec(map_name=cur, area_type="missing_prerequisite"),
                        "none", "escalate_main_llm", "none",
                        escalation_reason="背包没有鱼竿，无法抛竿：需要主 LLM 先决定拿鱼竿、买鱼竿还是换计划",
                        needs_escalation=True, notes=["missing_fishing_rod"], obstacles=obstacles)
        spots = brief.get("fishing_spots") or {}
        if not spots:
            return _out(cur, "escalate_to_main_llm", "fishing", "fishable_shore", intent,
                        DestinationSpec(map_name=cur, area_type="no_water_access"),
                        "none", "escalate_main_llm", "none",
                        escalation_reason="当前可达范围没有真实可抛竿岸边", needs_escalation=True, obstacles=obstacles)
        order = [m for m in (brief.get("fishing_maps") or list(spots)) if spots.get(m)]
        if not order:
            order = list(spots)
        chosen = next((m for m in order if m == cur and spots.get(m)), order[0])
        s = (spots.get(chosen) or [{}])[0]
        tile = s.get("stand") or None
        cands = [
            SearchCandidate(map_name=m, area_type="fishable_shore",
                            target_tile=tuple((spots.get(m) or [{}])[0].get("stand") or ()) or None,
                            reason=f"{m} 真实可抛竿岸边（开阔度 {(spots.get(m) or [{}])[0].get('clear', 1)}）",
                            confidence=round(max(0.4, 0.85 - i * 0.15), 2))
            for i, m in enumerate(order)
            if m != chosen and spots.get(m)
        ]
        local = chosen == cur
        return _out(
            cur,
            "exact_local_entity" if local else "cross_map_known_entity",
            "fishing", f"{chosen}_shore", intent,
            DestinationSpec(map_name=chosen, area_type="fishable_shore", target_tile=tuple(tile) if tile else None,
                            search_candidates=cands),
            "move_to_tile" if local else "cross_map_then_act",
            "local_primitive", "fish",
            {"casts": int(step.get("repeat") or 5), "dir": int(s.get("dir") or 2)},
            repeat=int(step.get("repeat") or 5),
            notes=[f"钓点来自真实导出：{chosen} 开阔度 {s.get('clear', 1)}" if s else ""], obstacles=obstacles,
        )

    # ---- 2. 实体（NPC / 宠物 / 动物）----
    if kind in ("npc", "pet", "animal"):
        # 2a. 当前图直接命中
        live_hint = brief.get("entity_live_location") or {}
        if live_hint.get("map_name") and str(live_hint.get("map_name")) == cur:
            if kind in ("pet", "animal"):
                eid = f"pet:{live_hint.get('name')}"
                pos = tuple(live_hint.get("position") or ()) or None
                return _out(
                    cur, "exact_local_entity", "entity_interaction", str(live_hint.get("display") or live_hint.get("name")), intent,
                    DestinationSpec(map_name=cur, area_type="entity_live_local", target_tile=pos, target_entity_id=eid),
                    "track_entity", "local_primitive", "pet_animal",
                    {"target_id": eid, "target_name": live_hint.get("name")},
                    dynamic=[{"id": eid, "name": live_hint.get("display") or live_hint.get("name"),
                              "position": live_hint.get("position"),
                              "relation": "宠物实时就在当前地图，直接 track_entity 追上再摸"}],
                    obstacles=obstacles,
                )
            if kind == "npc" and name:
                eid = f"npc:{name}"
                return _out(
                    cur, "exact_local_entity", "entity_interaction", name, intent,
                    DestinationSpec(map_name=cur, area_type="entity_live_local", target_entity_id=eid,
                                    target_tile=tuple(live_hint.get("position") or ()) or None),
                    "track_entity", "escalate_main_llm", "none", {"target_name": name},
                    escalation_reason="NPC 就在当前地图：追上后进入对话界面，由主 LLM 决定聊什么/送礼",
                    needs_escalation=True,
                    dynamic=[{"id": eid, "name": name, "position": live_hint.get("position"),
                              "relation": "目标 NPC 实时就在当前地图"}],
                    obstacles=obstacles,
                )

        for ent in local_ents:
            ent_name = str(ent.get("name") or "")
            ent_id = str(ent.get("id") or "")
            hit = bool(name and (name in ent_name or name.lower() in ent_id.lower()))
            if not hit and kind in ("pet", "animal") and str(ent.get("kind")) in ("pet", "animal"):
                hit = True
            if not hit:
                continue
            complex_ui = kind == "npc"
            return _out(
                cur, "exact_local_entity", "entity_interaction", ent_name, intent,
                DestinationSpec(map_name=cur, area_type="entity_live_local",
                                target_tile=tuple(ent.get("position") or ()) or None,
                                target_entity_id=ent_id),
                "track_entity",
                "escalate_main_llm" if complex_ui else "local_primitive",
                "none" if complex_ui else ("pet_animal" if kind in ("pet", "animal") else "interact"),
                {"target_id": ent_id, "target_name": ent_name},
                escalation_reason="到达 NPC 身边会触发对话界面，由主 LLM 决定聊什么/是否送礼" if complex_ui else "",
                needs_escalation=complex_ui,
                dynamic=[{"id": ent_id, "name": ent_name, "position": ent.get("position"),
                          "relation": f"目标 {ent_name} 就在当前地图，启用 track_entity 追踪"}],
                obstacles=obstacles,
            )

        # 2b. 跨图实时命中
        live = brief.get("entity_live_location") or {}
        live_map = str(live.get("map_name") or "")
        reachable = set(brief.get("reachable_maps") or {}) | {cur}
        if live_map and live_map in reachable:
            cands_key = "pet_candidates" if kind in ("pet", "animal") else "npc_schedule_candidates"
            cands = [
                SearchCandidate(map_name=str(c["map_name"]), area_type=str(c.get("area_type") or "search_zone"),
                                target_tile=tuple(c["target_tile"]) if c.get("target_tile") else None,
                                reason=str(c.get("reason") or "真实候选地点"), confidence=float(c.get("confidence") or 0.6))
                for c in (brief.get(cands_key) or [])
                if c.get("map_name") and c.get("map_name") != live_map
            ]
            complex_ui = kind == "npc"
            return _out(
                cur, "cross_map_known_entity", "cross_map_find_entity", name or str(live.get("display") or kind), intent,
                DestinationSpec(map_name=live_map, area_type="entity_live_cross_map",
                                target_tile=tuple(live.get("position") or ()) or None,
                                search_candidates=cands),
                "cross_map_then_track",
                "escalate_main_llm" if complex_ui else "local_primitive",
                "none" if complex_ui else "pet_animal",
                {"target_name": name or live.get("display")},
                escalation_reason="跨图到达并找到 NPC 后进入对话，由主 LLM 接管" if complex_ui else "",
                needs_escalation=complex_ui, obstacles=obstacles,
            )

        # 2c. 去向不明：真实日程/习性候选巡检
        key = "pet_candidates" if kind in ("pet", "animal") else "npc_schedule_candidates"
        raw_cands = [c for c in (brief.get(key) or []) if c.get("map_name") in reachable]
        if not raw_cands:
            return _out(cur, "escalate_to_main_llm", "search_unknown_entity", name or kind, intent,
                        DestinationSpec(map_name=cur, area_type="no_known_candidate"),
                        "none", "escalate_main_llm", "none",
                        escalation_reason=f"真实索引里没有 {name or kind} 的任何候选地点（日程为空且不在任何可达地图）",
                        needs_escalation=True, obstacles=obstacles)
        cands = [
            SearchCandidate(map_name=str(c["map_name"]), area_type=str(c.get("area_type") or "search_zone"),
                            target_tile=tuple(c["target_tile"]) if c.get("target_tile") else None,
                            reason=str(c.get("reason") or ""), confidence=float(c.get("confidence") or 0.5))
            for c in raw_cands[:5]
        ]
        first = cands[0]
        complex_ui = kind == "npc"
        return _out(
            cur, "search_candidates_unknown_location", "search_unknown_entity", name or kind, intent,
            DestinationSpec(map_name=first.map_name, area_type=first.area_type,
                            target_tile=first.target_tile, search_candidates=cands),
            "cross_map_then_track",
            "escalate_main_llm" if complex_ui else "local_primitive",
            "none" if complex_ui else "pet_animal",
            {"target_name": name},
            escalation_reason="巡检命中 NPC 后交由主 LLM 聊天" if complex_ui else "",
            needs_escalation=complex_ui,
            notes=[f"候选 {len(cands)} 个，第一站 {first.map_name}"], obstacles=obstacles,
        )

    # ---- 3. 矿洞 ----
    if kind == "mine":
        # 真实图层名是 UndergroundMine1..120 / MineShaft*；Mine 是入口地图，不是矿层。
        in_mine = bool(ctx.get("in_mine")) or str(cur).startswith(("UndergroundMine", "MineShaft"))
        if in_mine:
            return _out(cur, "exact_local_entity", "mine_descent", "mine_ladder", intent,
                        DestinationSpec(map_name=cur, area_type="mine_interior"),
                        "move_to_area", "local_primitive", "descend_mine", {}, repeat=1,
                        notes=["已在矿洞内，找真实下楼梯/竖井连接点"], obstacles=obstacles)
        ent = brief.get("mine_entrances") or []
        if not ent:
            return _out(cur, "escalate_to_main_llm", "mine_descent", "mine_entrance", intent,
                        DestinationSpec(map_name=cur, area_type="no_mine_entrance"),
                        "none", "escalate_main_llm", "none",
                        escalation_reason="当前可达范围没有真实矿洞入口（矿洞可能未解锁）", needs_escalation=True, obstacles=obstacles)
        target = ent[0]
        return _out(cur, "cross_map_known_entity", "mine_descent", str(target.get("map_name")), intent,
                    DestinationSpec(map_name=str(target["map_name"]), area_type="mine_entrance",
                                    target_tile=tuple(target["target_tile"]) if target.get("target_tile") else None,
                                    search_candidates=[
                                        SearchCandidate(map_name=str(c["map_name"]), area_type=str(c.get("area_type") or "mine_entrance"),
                                                        target_tile=tuple(c["target_tile"]) if c.get("target_tile") else None,
                                                        reason=str(c.get("reason") or ""), confidence=float(c.get("confidence") or 0.6))
                                        for c in ent[1:4]
                                    ]),
                    "cross_map_then_act", "local_primitive", "enter_mine", {}, obstacles=obstacles)

    # ---- 4. 商店（到达后是复杂界面 -> 主 LLM）----
    if kind == "shop":
        shops = brief.get("shops") or []
        if not shops:
            return _out(cur, "escalate_to_main_llm", "shopping", "shop", intent,
                        DestinationSpec(map_name=cur, area_type="no_shop"), "none", "escalate_main_llm", "none",
                        escalation_reason="没有真实商店地点可用", needs_escalation=True, obstacles=obstacles)
        target = shops[0]
        open_at = int(target.get("open") or 0)
        close_at = int(target.get("close") or 2400)
        closed = clock < open_at or clock >= close_at
        if closed:
            return _out(cur, "escalate_to_main_llm", "shopping", str(target["map_name"]), intent,
                        DestinationSpec(map_name=str(target["map_name"]), area_type="shop_closed"),
                        "none", "escalate_main_llm", "none",
                        escalation_reason=(
                            f"现在 {clock:04d}，{target['map_name']} 真实营业时间 {open_at:04d}-{close_at:04d} 已关门，"
                            "需要主 LLM 决定改计划或等明天"
                        ),
                        needs_escalation=True, notes=["shop_closed"], obstacles=obstacles)
        if money is not None and int(money) <= 0:
            return _out(cur, "escalate_to_main_llm", "shopping", str(target["map_name"]), intent,
                        DestinationSpec(map_name=str(target["map_name"]), area_type="shop_no_money"),
                        "none", "escalate_main_llm", "none",
                        escalation_reason="身上没钱，买东西必须先有钱（主 LLM 决定先卖货还是别的）",
                        needs_escalation=True, notes=["no_money"], obstacles=obstacles)
        return _out(cur, "cross_map_known_entity", "shopping", str(target["map_name"]), intent,
                    DestinationSpec(map_name=str(target["map_name"]),
                                    area_type=str(target.get("area_type") or "shop"),
                                    target_tile=tuple(target["target_tile"]) if target.get("target_tile") else None),
                    "cross_map_then_act", "escalate_main_llm", "none",
                    escalation_reason="到达柜台（店主旁）后是 ShopMenu 复杂界面，买卖决策由主 LLM 用交互工具完成",
                    needs_escalation=True, obstacles=obstacles)

    # ---- 5. 作物 / 采集 ----
    if kind == "crop":
        maps = brief.get("crop_maps") or []
        ready = [m for m in maps if m.get("target_tile")]
        wants_water = any(k in intent for k in ("浇水", "浇地", "浇一遍", "浇", "灌", "补水", "water"))
        wants_clean = any(k in intent for k in ("清理", "除草", "砍", "砸"))
        if wants_water:
            dest_map = cur if cur in ("Farm", "Greenhouse") else (ready[0]["map_name"] if ready else cur)
            return _out(cur, "exact_local_entity" if dest_map == cur else "cross_map_known_entity",
                        "farming", "water_crops", intent,
                        DestinationSpec(map_name=dest_map, area_type="farm_crop_area"),
                        "move_to_area" if dest_map == cur else "cross_map_then_act",
                        "local_primitive", "water_crops", {"count": 300}, repeat=1, obstacles=obstacles)
        if wants_clean:
            dest_map = cur if cur in ("Farm", "Greenhouse") else (ready[0]["map_name"] if ready else cur)
            return _out(cur, "exact_local_entity" if dest_map == cur else "cross_map_known_entity",
                        "farming", "clear_debris", intent,
                        DestinationSpec(map_name=dest_map, area_type="farm_crop_area"),
                        "move_to_area" if dest_map == cur else "cross_map_then_act",
                        "local_primitive", "use_tool", {"tool": "scythe"}, repeat=1, obstacles=obstacles)
        if not ready:
            return _out(cur, "escalate_to_main_llm", "farming", "ready_crop", intent,
                        DestinationSpec(map_name=cur, area_type="no_ready_crop"), "none", "escalate_main_llm", "none",
                        escalation_reason="真实地图里没有成熟可收获的作物（可能已收完或还没长好）",
                        needs_escalation=True, notes=["no_ready_crop"], obstacles=obstacles)
        target = ready[0]
        dest_map = str(target["map_name"])
        return _out(cur, "exact_local_entity" if dest_map == cur else "cross_map_known_entity",
                    "farming", "ready_crop", intent,
                    DestinationSpec(map_name=dest_map, area_type="farm_crop_area",
                                    target_tile=tuple(target["target_tile"]) if target.get("target_tile") else None),
                    "move_to_tile" if dest_map == cur else "cross_map_then_act",
                    "local_primitive", "harvest", {"count": 1}, repeat=1, obstacles=obstacles)

    if kind == "forage":
        maps = brief.get("forage_maps") or []
        if not maps:
            return _out(cur, "escalate_to_main_llm", "foraging", "forage_item", intent,
                        DestinationSpec(map_name=cur, area_type="no_forage"), "none", "escalate_main_llm", "none",
                        escalation_reason="真实地图上没有可采集物（当前可达范围都没有）",
                        needs_escalation=True, notes=["no_forage"], obstacles=obstacles)
        cur_has = next((m for m in maps if str(m.get("map_name")) == cur), None)
        if cur_has is not None:
            return _out(cur, "exact_local_entity", "foraging", "forage_item", intent,
                        DestinationSpec(map_name=cur, area_type=str(cur_has.get("area_type") or "forage_area"),
                                        target_tile=tuple(cur_has["target_tile"]) if cur_has.get("target_tile") else None),
                        "move_to_tile", "local_primitive", "collect_forage", {}, obstacles=obstacles)
        cands = [
            SearchCandidate(map_name=str(m["map_name"]), area_type=str(m.get("area_type") or "forage_area"),
                            target_tile=tuple(m["target_tile"]) if m.get("target_tile") else None,
                            reason=str(m.get("reason") or ""), confidence=round(max(0.35, 0.85 - i * 0.15), 2))
            for i, m in enumerate(maps[:5])
            if m.get("map_name")
        ]
        first = cands[0]
        return _out(cur, "search_candidates_unknown_location", "foraging", "forage_item", intent,
                    DestinationSpec(map_name=first.map_name, area_type=first.area_type,
                                    target_tile=first.target_tile, search_candidates=cands),
                    "cross_map_then_act", "local_primitive", "collect_forage", {},
                    notes=[f"按真实采集物分布巡检 {len(cands)} 个地点"], obstacles=obstacles)

    # ---- 6. 回家睡觉 ----
    if kind == "home" or str(step.get("goal_type")) == "return_and_rest":
        home = (brief.get("home") or {}).get("map_name") or "FarmHouse"
        return _out(cur, "exact_local_entity" if home == cur else "cross_map_known_entity",
                    "return_and_rest", "home", intent,
                    DestinationSpec(map_name=home, area_type="farmhouse_interior"),
                    "move_to_tile" if home == cur else "cross_map_then_act",
                    "local_primitive", "sleep", {}, obstacles=obstacles)

    # ---- 7. 节日 ----
    if kind == "festival":
        fest = brief.get("festival") or {}
        if not fest.get("is_festival"):
            return _out(cur, "escalate_to_main_llm", "festival", "festival_grounds", intent,
                        DestinationSpec(map_name=cur, area_type="not_festival_day"), "none", "escalate_main_llm", "none",
                        escalation_reason="今天不是节日（真实节日状态 false），不需要去节日现场",
                        needs_escalation=True, notes=["not_festival_day"], obstacles=obstacles)
        if not fest.get("map_name"):
            return _out(cur, "escalate_to_main_llm", "festival", "festival_grounds", intent,
                        DestinationSpec(map_name=cur, area_type="festival_map_missing"), "none", "escalate_main_llm", "none",
                        escalation_reason="节日状态为真，但没有真实节日地图快照（需先抓一次 festival_snapshot），不能编造现场",
                        needs_escalation=True, notes=["festival_map_missing"], obstacles=obstacles)
        return _out(cur, "cross_map_known_entity", "festival", str(fest.get("festival_id") or "festival"), intent,
                    DestinationSpec(map_name=str(fest.get("map_name")), area_type="festival_grounds"),
                    "cross_map_then_act", "escalate_main_llm", "none",
                    escalation_reason="节日现场会弹出节日菜单/活动选项，由主 LLM 决策",
                    needs_escalation=True, obstacles=obstacles)

    # ---- 8. 探索 / 兜底 ----
    if kind in ("exploration", "area") or str(step.get("goal_type")) == "area_exploration":
        reach = brief.get("reachable_maps") or {}
        picks = [m for m, h in sorted(reach.items(), key=lambda kv: kv[1]) if m != cur][:4]
        if not picks:
            return _out(cur, "escalate_to_main_llm", "exploration", cur, intent,
                        DestinationSpec(map_name=cur, area_type="no_reachable_map"), "none", "escalate_main_llm", "none",
                        escalation_reason="没有可达的其它地图", needs_escalation=True, obstacles=obstacles)
        return _out(cur, "cross_map_known_entity", "exploration", picks[0], intent,
                    DestinationSpec(map_name=picks[0], area_type="exploration_target",
                                    search_candidates=[
                                        SearchCandidate(map_name=m, area_type="exploration_target", reason="可达地图",
                                                        confidence=round(max(0.3, 0.7 - i * 0.15), 2))
                                        for i, m in enumerate(picks[1:])
                                    ]),
                    "cross_map_then_act", "local_primitive", "explore", {}, obstacles=obstacles)

    return _out(cur, "escalate_to_main_llm", str(step.get("goal_type") or "unknown"), name or kind, intent,
                DestinationSpec(map_name=cur, area_type="needs_clarification"), "none",
                "escalate_main_llm", "none",
                escalation_reason="小计划缺少可接地的真实目标（kind 不明确或索引缺失），交主 LLM 澄清",
                needs_escalation=True, obstacles=obstacles)
