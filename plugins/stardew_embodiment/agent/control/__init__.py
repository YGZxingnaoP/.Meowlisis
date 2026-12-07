# -*- coding: utf-8 -*-
"""Stardew v2 语义运行核：主 LLM 宏计划 -> WT v2 四态接地 -> 真实执行器。

设计原则（与 implementation_plan 对齐）：
- 主 LLM 只出"带明确行动指向"的 MacroPlanStep（允许 location_hint=unknown），不编坐标；
- WT v2 负责把每一步接地成真实地图/候选巡检/简单原语；
- 执行器只走 52 个真实 Mod 原语，遇到复杂界面立刻挂起升级主 LLM；
- P0/P1/P2/P3 分级中断 + plan_epoch 乐观锁 + 双阶段快照，保证"说的和做的一致"；
- prompt_hint 走 O(1) 内存快照，零轮询、零阻塞。

实现按职责拆分在 ctl_base / ctl_planning / ctl_ui / ctl_tasks / ctl_events / controller。
"""
from __future__ import annotations

from .ctl_base import (
    COMPLEX_UI_TOOLS,
    MINE_INTERIOR_RE,
    UI_TOOL_ALIASES,
    ControlBaseMixin,
    TokenLedger,
)
from .ctl_events import ControlEventsMixin
from .ctl_planning import ControlPlanningMixin
from .ctl_tasks import ControlTasksMixin
from .ctl_ui import ControlUIMixin
from .controller import StardewAgentController

__all__ = [
    "StardewAgentController",
    "TokenLedger",
    "COMPLEX_UI_TOOLS",
    "UI_TOOL_ALIASES",
    "MINE_INTERIOR_RE",
    "ControlBaseMixin",
    "ControlPlanningMixin",
    "ControlUIMixin",
    "ControlTasksMixin",
    "ControlEventsMixin",
]
