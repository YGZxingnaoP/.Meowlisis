# -*- coding: utf-8 -*-
"""执行器共享类型与常量（由 executor_v2 拆出）。"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Tuple

ProgressFn = Callable[[str], None]

DIR_NAME = {0: "up", 1: "right", 2: "down", 3: "left"}

# WT 的本地原语 -> 真实 Mod 工具
PRIMITIVE_TO_TOOL = {
    # —— 移动/探索类（移动本身由 MD 负责，这里只用于"进入"类动作）——
    "leave_mine": "leave_mine",
    "travel": "travel_to",
    # —— 农业 ——
    "fish": "fish",
    "water_crops": "water_crops",
    "refill_can": "refill_can",
    "harvest": "harvest_crops",
    "till_area": "till_area",
    "clear_area": "clear_area",
    "plant_seeds": "plant_seeds",
    "chop_tree": "use_tool",
    "mine_rock": "use_tool",
    "use_tool": "use_tool",
    "collect_forage": "interact",
    "pickup": "interact",
    # —— 交互/社交/商店 ——
    "interact": "interact",
    "dialogue": "dialogue",
    "give_gift": "give_gift",
    "open_shop": "open_shop",
    "buy": "buy",
    "sell": "sell",
    "pet_animal": "interact",
    # —— 生活/背包 ——
    "sleep": "sleep",
    "store_items": "store_items",
    "take_items": "take_items",
    "tidy_backpack": "tidy_backpack",
    "ship_item": "ship_items",
    "ship_items": "ship_items",
    "eat": "eat",
    "craft": "craft",
    "cook": "cook",
    # —— 动物/建筑 ——
    "care_animals": "care_animals",
    "buy_animal": "buy_animal",
    "build": "build",
    "place_item": "place_item",
    "gift_info": "gift_info",
    "quest_board": "quest_board",
    "upgrade_tool": "upgrade_tool",
    "upgrade_house": "upgrade_house",
    "check_crab_pots": "check_crab_pots",
    # —— 其它真实工具 ——
    "festival": "festival",
    "fight": "fight",
    "watch_tv": "watch_tv",
    "crack_geodes": "crack_geodes",
    "donate_museum": "donate_museum",
    "bundle_info": "bundle_info",
    "donate_bundles": "donate_bundles",
    "choose_profession": "choose_profession",
}

COMPLEX_MENU_HINTS = ("Dialogue", "ShopMenu", "NamingMenu", "CarpenterMenu", "Festival", "LevelUp", "ShippingMenu", "AnimalQuery")

BUSY_HINTS = ("还在执行", "正在执行", "请稍后")
PRECONDITION_HINTS = ("背包满", "没有鱼竿", "体力", "打烊", "商店", "没有可以交互", "背包里没有", "拿不下")


@dataclass
class ExecResult:
    ok: bool = False
    mode: str = ""
    action: str = ""
    travel_legs: List[str] = field(default_factory=list)
    steps: int = 0
    searched: List[str] = field(default_factory=list)
    needs_escalation: bool = False
    escalation_reason: str = ""
    message: str = ""
    final_map: str = ""
    final_pos: Tuple[int, int] = (0, 0)
    elapsed_sec: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok, "mode": self.mode, "action": self.action,
            "travel_legs": list(self.travel_legs), "steps": self.steps,
            "searched": list(self.searched), "needs_escalation": self.needs_escalation,
            "escalation_reason": self.escalation_reason, "message": self.message,
            "final_map": self.final_map, "final_pos": list(self.final_pos),
            "elapsed_sec": round(self.elapsed_sec, 2),
        }
