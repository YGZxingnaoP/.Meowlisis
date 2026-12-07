# -*- coding: utf-8 -*-
"""真实世界索引：把 Mod 只读导出的 datasets/real_world 变成运行时/训练共用的查询层。

数据来源（全部真实导出，零手工坐标）：
- locations.json / maps/*.json / mines/level_*.json  逐格地图、碰撞、物体、建筑、warps
- fishing_spots.json      真实可抛竿站立格（/world/fishing_spots）
- npcs_and_pets.json      全部 NPC 与宠物实时归属 + 当日真实 Schedule
- world_graph.json        真实跨图连通边（warps + 建筑门）
- special_maps.json       节日 / 危险矿洞 / 当前矿层

运行时可注入实时快照（update_live），训练时直接用落盘快照。
"""
from __future__ import annotations

import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from .world_entities import WorldEntitiesMixin
from .world_farm import WorldFarmMixin
from .world_index import (
    AREA_BY_MAP,
    DEFAULT_DATA_DIR,
    MINE_MAPS,
    PLUGIN_ROOT,
    SHOP_MAPS,
    MapInfo,
    WorldIndexMixin,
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


@dataclass
class WorldData(WorldIndexMixin, WorldFarmMixin, WorldEntitiesMixin):
    data_dir: Path = DEFAULT_DATA_DIR
    locations: Dict[str, MapInfo] = field(default_factory=dict)
    _maps: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    _map_index: Dict[str, Path] = field(default_factory=dict)
    fishing: Dict[str, List[Dict[str, Any]]] = field(default_factory=dict)
    npcs: List[Dict[str, Any]] = field(default_factory=list)
    pets: List[Dict[str, Any]] = field(default_factory=list)
    graph_edges: List[Dict[str, Any]] = field(default_factory=list)
    graph_nodes: List[Dict[str, Any]] = field(default_factory=list)
    special: Dict[str, Any] = field(default_factory=dict)
    festival_truth: Dict[str, Any] = field(default_factory=dict)
    live_weather: str = "sun"
    live_clock: int = 600
    live_map: str = ""
    npc_obs: Dict[str, List[Dict[str, Any]]] = field(default_factory=dict)
    npc_sched_archive: Dict[str, Dict[int, Dict[str, Any]]] = field(default_factory=dict)
    _adj: Dict[str, List[Dict[str, Any]]] = field(default_factory=dict)
    _crop_index: Optional[Dict[str, List[Dict[str, Any]]]] = None
    _forage_index: Optional[Dict[str, List[Dict[str, Any]]]] = None
    _game_data: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    _farm_plots_cache: Dict[str, List[Dict[str, Any]]] = field(default_factory=dict)
    _lock: threading.RLock = field(default_factory=threading.RLock)
    loaded: bool = False


_GLOBAL: Optional[WorldData] = None


def get_world_data(data_dir: Optional[Path | str] = None, reload: bool = False) -> WorldData:
    global _GLOBAL
    if _GLOBAL is None or reload:
        _GLOBAL = WorldData(data_dir=Path(data_dir) if data_dir else DEFAULT_DATA_DIR).load()
    return _GLOBAL
