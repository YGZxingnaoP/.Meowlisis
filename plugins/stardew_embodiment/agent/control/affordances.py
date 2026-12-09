"""把 state 变成 LLM 可比较的机会；只暴露真正需要本地封装的设施批处理。

商店/升级/买动物/出货等服务不在 state 里每轮硬推；由主 LLM 在需要时
用 goal_type=capability 显式调用，避免把注意力引向“去升级”。
"""
from __future__ import annotations

from typing import Any, Dict, List

def build_capabilities(inventory: List[Dict[str, Any]], player: Dict[str, Any],
                       machines: List[Dict[str, Any]],
                       action_tiles: List[Dict[str, Any]] | None = None,
                       festival: bool = False,
                       furniture: List[Dict[str, Any]] | None = None,
                       event_up: bool = False) -> List[Dict[str, Any]]:
    caps: List[Dict[str, Any]] = []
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
    return caps
