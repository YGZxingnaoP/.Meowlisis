# -*- coding: utf-8 -*-
"""旧路径兼容 shim：真实世界索引已拆分到 agent/perception/，此处仅 re-export。"""
from __future__ import annotations

from .perception.world_data import (
    AREA_BY_MAP,
    DEFAULT_DATA_DIR,
    MINE_MAPS,
    PLUGIN_ROOT,
    SHOP_MAPS,
    MapInfo,
    WorldData,
    get_world_data,
)

__all__ = [
    "WorldData",
    "MapInfo",
    "get_world_data",
    "DEFAULT_DATA_DIR",
    "PLUGIN_ROOT",
    "AREA_BY_MAP",
    "SHOP_MAPS",
    "MINE_MAPS",
]
