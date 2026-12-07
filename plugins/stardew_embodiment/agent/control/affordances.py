# -*- coding: utf-8 -*-
"""把 state 变成 LLM 可比较的机会/能力；不生成计划。"""
from __future__ import annotations

from typing import Any, Dict, List


def build_capabilities(inventory: List[Dict[str, Any]], player: Dict[str, Any],
                       machines: List[Dict[str, Any]],
                       action_tiles: List[Dict[str, Any]] | None = None,
                       festival: bool = False,
                       furniture: List[Dict[str, Any]] | None = None,
                       event_up: bool = False) -> List[Dict[str, Any]]:
    slots = int(player.get("inventory_slots") or 12)
    names = [(str(i.get("name") or ""), int(i.get("count") or 0)) for i in inventory]
    caps: List[Dict[str, Any]] = []

    def add(cid, where, requires, ok, blocked, time_hint="约10分钟"):
        caps.append({"id": cid, "where": where, "available": bool(ok),
                     "requires": requires, "blocked_reason": "" if ok else blocked,
                     "params_schema": {"capability": cid}, "time_hint": time_hint})

    # 价格/材料不写死：LLM 自己猜、自己写 notes，猜错按游戏结果自己承担。
    target_slots = 24 if slots < 24 else (36 if slots < 36 else None)
    if target_slots is None:
        add("upgrade_backpack", "SeedShop", {"target_slots": 36}, False, "背包已最大")
    else:
        add("upgrade_backpack", "SeedShop",
            {"target_slots": target_slots, "price": "LLM 自己记"}, True, "")
    add("upgrade_house", "ScienceHouse",
        {"price": "LLM 自己记", "materials": "LLM 自己记"}, True, "", "约20分钟")
    add("upgrade_tool", "Blacksmith",
        {"price": "LLM 自己记", "materials": "LLM 自己记"}, True, "", "约20分钟")
    if machines:
        add("machine_collect", str(player.get("location") or ""),
            {"machines": len(machines)}, True, "", "约5分钟")
    if festival:
        add("festival_join", str(player.get("location") or ""),
            {"festival": True}, True, "", "约30分钟")
    if event_up:
        add("event_skip", str(player.get("location") or ""),
            {"event": True}, True, "", "约1分钟")
    add("buy_animal", "AnimalShop", {"price": "LLM 自己记"}, True, "", "约20分钟")
    non_tools = [name for name, n in names if n > 0 and name and "剑" not in name
                 and "斧" not in name and "镐" not in name and "锄" not in name
                 and "喷壶" not in name and "镰刀" not in name and "鱼竿" not in name]
    add("sell_items", str(player.get("location") or ""),
        {"item": "背包中的非工具物品"},
        bool(non_tools), "背包里没有可卖的非工具物品", "约5分钟")
    add("ship_all", "Farm",
        {"items": "运行时背包里所有非工具物品"},
        bool(non_tools), "背包里没有可放进发货箱的非工具物品", "约5分钟")
    add("place_item", str(player.get("location") or ""),
        {"item": "可放置物品"}, bool(non_tools),
        "背包里没有可放置物品", "约2分钟")
    if action_tiles:
        labels = []
        for a in action_tiles:
            label = str(a.get("action") or "").split()[0]
            if label and label not in labels:
                labels.append(label)
        caps.append({
            "id": "facility_batch", "where": str(player.get("location") or ""),
            "available": True, "requires": {"actions": labels},
            "blocked_reason": "", "time_hint": "约5分钟",
            "params_schema": {"capability": "facility_batch", "action": "Mailbox|QuestBoard|TV|Minecart|..."},
            "actions": labels,
        })
    if furniture:
        names = [str(f.get("name")) for f in furniture if f.get("name")]
        caps.append({
            "id": "furniture_interact", "where": str(player.get("location") or ""),
            "available": True, "requires": {"furniture": names}, "blocked_reason": "",
            "time_hint": "约2分钟",
            "params_schema": {"capability": "furniture_interact", "name": "TV|Bed|Chest|..."},
            "furniture": names,
        })
    # 通用工具逃生口：57 个 Mod 工具里没有专门 capability 的，可由 LLM 显式发起；
    # 仍然本地执行、不逐次调 LLM。参数由工具自己的 schema 约束。
    caps.append({
        "id": "tool_call", "where": str(player.get("location") or ""),
        "available": True, "requires": {"tool": "Mod 工具名", "args": "dict"},
        "blocked_reason": "", "time_hint": "按工具",
        "params_schema": {"capability": "tool_call", "tool": "buy_animal|sell|cook|craft|watch_tv|quest_board|...", "args": {}},
    })
    return caps


def build_opportunities(brief: Dict[str, Any]) -> List[Dict[str, Any]]:
    opps: List[Dict[str, Any]] = []
    slots = int(brief.get("inventory_slots") or 12)
    used = int(brief.get("used_slots") or 0)
    money = int(brief.get("money") or 0)
    reqs = {}
    if slots < 36:
        target = 24 if slots < 24 else 36
        opps.append({"id": "upgrade_backpack", "where": "SeedShop",
                     "reason": f"背包 {slots} 格，下一档 {target} 格",
                     "cost_gold": "LLM 自己记",
                     "time_hint": "约 10 分钟", "priority_hint": "high"})
    opps.append({"id": "upgrade_house", "where": "ScienceHouse",
                 "reason": "农舍升级条件可由 LLM 自己记/猜，按 Robin 结果修正",
                 "cost_gold": "LLM 自己记",
                 "time_hint": "约 20 分钟", "priority_hint": "medium"})
    opps.append({"id": "upgrade_tool", "where": "Blacksmith",
                 "reason": "工具升级条件可由 LLM 自己记/猜，按 Clint 结果修正",
                 "cost_gold": "LLM 自己记",
                 "time_hint": "约 20 分钟", "priority_hint": "medium"})
    mine = brief.get("in_mine")
    mine_level = brief.get("mine_level")
    opps.append({"id": "mine", "where": "Mine",
                 "reason": f"矿洞第 {mine_level} 层" if mine else "矿洞入口可去",
                 "time_hint": "按体力/时间", "priority_hint": "medium"})
    seeds = brief.get("seeds") or []
    if seeds:
        opps.append({"id": "farm", "where": "Farm",
                     "reason": f"背包有 {len(seeds)} 种种子", "time_hint": "按地块",
                     "priority_hint": "medium"})
    elif money >= 0:
        opps.append({"id": "buy_seeds", "where": "SeedShop",
                     "reason": "没有种子，可买当季种子", "cost_gold": "unknown",
                     "time_hint": "约 10 分钟", "priority_hint": "medium"})
    if used >= slots:
        opps.append({"id": "ship_items", "where": "Farm",
                     "reason": "背包已满，先腾格", "time_hint": "约 10 分钟",
                     "priority_hint": "high"})
    if brief.get("has_rod"):
        opps.append({"id": "fishing", "where": brief.get("location") or "",
                     "reason": "背包有鱼竿，附近有真实可钓岸边",
                     "time_hint": "按体力/时间", "priority_hint": "medium"})
    pets = brief.get("pets") or []
    if pets:
        opps.append({"id": "pet", "where": brief.get("location") or "",
                     "reason": f"附近有宠物 {pets[0].get('name') or ''}",
                     "time_hint": "约 2 分钟", "priority_hint": "medium"})
    npcs = brief.get("nearby_npcs") or []
    if npcs:
        opps.append({"id": "talk_npc", "where": brief.get("location") or "",
                     "reason": f"附近有 {npcs[0].get('name') or 'NPC'}，可以聊天",
                     "time_hint": "约 5 分钟", "priority_hint": "medium"})
    machines = brief.get("machines") or []
    if machines:
        opps.append({"id": "machine_collect", "where": brief.get("location") or "",
                     "reason": f"当前地图有 {len(machines)} 台机器可查看/收产物",
                     "time_hint": "约 5 分钟", "priority_hint": "medium"})
    action_tiles = brief.get("action_tiles") or []
    if action_tiles:
        opps.append({"id": "interact_action", "where": brief.get("location") or "",
                     "reason": f"当前地图有 {len(action_tiles)} 个可交互 Action（信箱/电视/任务板等）",
                     "time_hint": "约 5 分钟", "priority_hint": "low"})
    return opps
