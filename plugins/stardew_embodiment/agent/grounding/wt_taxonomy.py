"""WT v3 单一真值口径：目标类型、本地原语、12 动作族与门禁常量。"""
from __future__ import annotations

from typing import Dict, FrozenSet, Tuple

VALID_TARGET_KINDS: FrozenSet[str] = frozenset({
    "tree",
    "rock",
    "debris",
    "exploration",
    "forage",
    "water_shore",
    "water_source",
    "crop",
    "pet",
    "animal",
    "npc",
    "mine",
    "shipping_bin",
    "chest",
    "machine",
    "tv",
    "shop",
    "festival",
    "home",
})

KIND_TO_PRIMITIVES: Dict[str, FrozenSet[str]] = {
    "tree": frozenset({"chop_tree", "use_tool"}),
    "rock": frozenset({"mine_rock", "use_tool"}),
    "debris": frozenset({"clear_area", "use_tool"}),
    "exploration": frozenset({"explore"}),
    "forage": frozenset({"collect_forage"}),
    "water_shore": frozenset({"fish"}),
    "water_source": frozenset({"refill_can"}),
    "crop": frozenset({"harvest", "water_crops", "plant_seeds", "till_area"}),
    "pet": frozenset({"pet_animal"}),
    "animal": frozenset({"pet_animal"}),
    "npc": frozenset({"interact"}),
    "mine": frozenset({"enter_mine", "descend_mine"}),
    "shipping_bin": frozenset({"ship_items"}),
    "chest": frozenset({"store_items", "tidy_backpack"}),
    "machine": frozenset({"interact"}),
    "tv": frozenset({"interact"}),
    "shop": frozenset({"interact"}),
    "festival": frozenset(),
    "home": frozenset({"sleep"}),
}

LOCAL_PRIMITIVES: FrozenSet[str] = frozenset({
    "chop_tree",
    "mine_rock",
    "clear_area",
    "use_tool",
    "explore",
    "collect_forage",
    "fish",
    "harvest",
    "water_crops",
    "plant_seeds",
    "till_area",
    "refill_can",
    "pet_animal",
    "interact",
    "enter_mine",
    "descend_mine",
    "ship_items",
    "store_items",
    "tidy_backpack",
    "sleep",
    "none",
})

PRIMITIVE_REQUIRED_TOOL: Dict[str, str] = {
    "chop_tree": "Axe",
    "mine_rock": "Pickaxe",
    "fish": "FishingRod",
    "refill_can": "WateringCan",
}

ACTION_FAMILY_MAP: Dict[str, Tuple[str, ...]] = {
    "chop_tree": ("chop_tree",),
    "mine_rock": ("mine_rock", "enter_mine", "descend_mine"),
    "clear_area": ("clear_area", "use_tool"),
    "explore": ("explore", "collect_forage"),
    "fish": ("fish",),
    "crop_work": ("harvest", "water_crops", "plant_seeds", "till_area"),
    "refill_can": ("refill_can",),
    "pet_animal": ("pet_animal",),
    "npc_interact": ("interact",),
    "ship_items": ("ship_items",),
    "store_items": ("store_items", "tidy_backpack"),
    "home_and_escalate": ("sleep", "none"),
}

ACTION_FAMILIES: Tuple[str, ...] = tuple(ACTION_FAMILY_MAP)

FAMILY_TARGET_QUOTAS: Dict[str, int] = {
    "chop_tree": 2700,
    "mine_rock": 2700,
    "clear_area": 2400,
    "explore": 2100,
    "fish": 2700,
    "crop_work": 3000,
    "refill_can": 1800,
    "pet_animal": 2400,
    "npc_interact": 2700,
    "ship_items": 2100,
    "store_items": 2400,
    "home_and_escalate": 3000,
}

VAL_MAP_FAMILY: FrozenSet[str] = frozenset({"Forest", "Woods", "Backwoods"})
TEST_MAP_FAMILY: FrozenSet[str] = frozenset({"SkullCave", "Caldera", "Beach", "BeachNightMarket"})

PER_FAMILY_F1_GATES: Dict[str, float] = {
    "chop_tree": 0.92,
    "mine_rock": 0.90,
    "clear_area": 0.90,
    "explore": 0.90,
    "fish": 0.94,
    "crop_work": 0.92,
    "refill_can": 0.92,
    "pet_animal": 0.93,
    "npc_interact": 0.92,
    "ship_items": 0.92,
    "store_items": 0.90,
    "home_and_escalate": 0.95,
}

CRITICAL_CONFUSION_CAPS: Dict[Tuple[str, str], float] = {
    ("chop_tree", "explore"): 0.02,
    ("chop_tree", "clear_area"): 0.03,
    ("refill_can", "fish"): 0.02,
    ("store_items", "home_and_escalate"): 0.02,
    ("pet_animal", "home_and_escalate"): 0.01,
}

def primitive_to_family(primitive_cmd: str, resolution_mode: str) -> str:
    """把 primitive_cmd 归并到 12 动作族；升级语义固定归 home_and_escalate。"""
    if resolution_mode == "escalate_to_main_llm":
        return "home_and_escalate"
    for family, primitives in ACTION_FAMILY_MAP.items():
        if primitive_cmd in primitives:
            return family
    raise ValueError(f"primitive_cmd 不在 12 动作族映射内: {primitive_cmd!r}")
