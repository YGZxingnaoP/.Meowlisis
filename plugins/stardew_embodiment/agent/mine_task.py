# -*- coding: utf-8 -*-
"""兼容 shim：实现已拆分到 `agent/tasks/`，旧路径继续导出原有公开名。"""
from __future__ import annotations

from .tasks.mine_base import (
    ELEVATOR,
    EXIT,
    LADDER,
    MINE_NAME_RE,
    ORE_IDS,
    ROCK_NAMES,
    SHAFT,
)
from .tasks.mine_task import MineTask

__all__ = [
    "ELEVATOR",
    "EXIT",
    "LADDER",
    "MINE_NAME_RE",
    "MineTask",
    "ORE_IDS",
    "ROCK_NAMES",
    "SHAFT",
]
