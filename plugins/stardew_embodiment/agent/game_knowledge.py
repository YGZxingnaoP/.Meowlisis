# -*- coding: utf-8 -*-
"""GameKnowledgeGuard：只保留能从真实游戏数据核实的硬规则。

原则：
- 商店营业时间、NPC 日程、节日时间一律不写死；这些必须从 Data/Shops、Data/Characters、
  Data/Festivals 导出或由游戏实际状态判断。没有数据时诚实返回 unknown，绝不猜测。
- 宵禁/体力阈值是“数字人的行动策略”，不是游戏事实，明确标注 policy。
"""
from __future__ import annotations

from typing import Any, Dict, Tuple


def parse_clock_int(clock_str: str) -> int:
    """把 '09:30' / '23:30' 转为星露谷整数时间 930 / 2330。"""
    digits = "".join(ch for ch in str(clock_str) if ch.isdigit())
    return int(digits) if digits else 600


def check_shop_open(shop_id: str, weekday: int, clock_int: int) -> Tuple[bool, str]:
    """没有 Data/Shops 数据时不判断营业；交给游戏实际状态/主 LLM。"""
    return True, f"{shop_id} 营业时间未从游戏数据导出，按游戏实际状态判断"


def lookup_npc_hint(npc_name: str, weather: str, clock_int: int) -> Dict[str, str]:
    """没有 Data/Characters 日程数据时不猜 NPC 位置。"""
    return {
        "likely_map": "unknown",
        "hint": f"没有 {npc_name} 的真实日程数据；先用游戏状态/WorldTranslator 观察，或问游戏内 NPC",
    }


def evaluate_curfew_and_vitals(
    clock_int: int,
    energy: int,
    max_energy: int,
    health: int,
    max_health: int,
    current_map: str,
) -> Dict[str, Any]:
    """数字人行动策略（policy）：血量/体力/时间的安全边界，不是对游戏规则的断言。"""
    if max_health > 0 and (health / max_health) < 0.25:
        return {"level": "P0_VITALS", "action": "eat_or_retreat", "reason": f"血量危险 ({health}/{max_health})"}
    if clock_int >= 2330 and current_map != "FarmHouse":
        return {
            "level": "P0_CURFEW",
            "action": "force_return_farmhouse",
            "reason": "策略红线 23:30：留出回农舍的余量，避免晕倒",
        }
    if max_energy > 0 and (energy / max_energy) < 0.10:
        return {"level": "P0_VITALS", "action": "eat_or_rest", "reason": f"体力见底 ({energy}/{max_energy})"}
    if clock_int >= 2230 and current_map != "FarmHouse":
        return {
            "level": "SOFT_CURFEW",
            "action": "wrap_up_and_go_home",
            "reason": "策略提醒 22:30：手头忙完准备回农舍",
        }
    return {"level": "OK", "action": "continue", "reason": "状态良好"}
