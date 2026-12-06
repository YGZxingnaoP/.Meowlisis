# -*- coding: utf-8 -*-
"""
MapManager & EntityManager
严格规则：
- 模块之间不得私自篡改地图矩阵，所有地图更新由 MapManager 统一管理并通过事件通知订阅者。
- 以坐标作为基础索引，物体按独立 ID 关联，禁止因可交互属性覆盖不可通行属性。
"""
from __future__ import annotations

from typing import Any, Callable, Dict, List, Optional, Tuple
from .schemas import DynamicEntity, TileCell, WorldObject


class MapManager:
    def __init__(self, map_name: str = "farm", width: int = 14, height: int = 10) -> None:
        self.map_name = map_name
        self.width = width
        self.height = height
        self.version = 1
        self.player_pos: Tuple[int, int] = (1, 1)
        self.tiles: List[List[TileCell]] = [
            [TileCell(x=x, y=y) for x in range(width)] for y in range(height)
        ]
        self.objects: Dict[str, WorldObject] = {}
        self.change_history: List[Dict[str, Any]] = []
        self._listeners: List[Callable[[Dict[str, Any]], None]] = []

    def subscribe(self, callback: Callable[[Dict[str, Any]], None]) -> None:
        self._listeners.append(callback)

    def _emit_change(self, event: Dict[str, Any]) -> None:
        self.version += 1
        event["map_version"] = self.version
        self.change_history.append(event)
        for cb in list(self._listeners):
            cb(event)

    def in_bounds(self, x: int, y: int) -> bool:
        return 0 <= x < self.width and 0 <= y < self.height

    def upsert_object(self, obj: WorldObject) -> None:
        x, y = obj.position
        if not self.in_bounds(x, y):
            return
        self.objects[obj.id] = obj
        cell = self.tiles[y][x]
        if obj.id not in cell.object_ids:
            cell.object_ids.append(obj.id)
        # 关键约束：不可通行与可交互独立保存，绝不互相覆盖
        if not obj.passable:
            cell.collision = True
            cell.passable = "conditional" if obj.destructible else "blocked"
        if obj.destructible:
            cell.destructible = True
            cell.break_cost = max(cell.break_cost, obj.break_cost)
        if obj.interactable:
            cell.interaction_type = "breakable" if obj.destructible else "operable"
        cell.state = obj.state
        self._emit_change({"type": "object_upsert", "object_id": obj.id, "pos": [x, y]})

    def remove_object(self, obj_id: str) -> bool:
        obj = self.objects.pop(obj_id, None)
        if obj is None:
            return False
        x, y = obj.position
        cell = self.tiles[y][x]
        cell.object_ids = [oid for oid in cell.object_ids if oid != obj_id]
        # 重新聚合该格残余物体的碰撞与破坏属性
        remaining = [self.objects[oid] for oid in cell.object_ids if oid in self.objects]
        cell.collision = any(not o.passable for o in remaining)
        cell.destructible = any(o.destructible for o in remaining)
        cell.break_cost = max((o.break_cost for o in remaining), default=0)
        cell.passable = (
            "passable"
            if not cell.collision
            else ("conditional" if cell.destructible else "blocked")
        )
        cell.interaction_type = "operable" if any(o.interactable for o in remaining) else "none"
        self._emit_change({"type": "object_removed", "object_id": obj_id, "pos": [x, y]})
        return True

    def to_channels_2d(self, target_pos: Optional[Tuple[int, int]] = None) -> List[List[List[float]]]:
        """导出 (8, H, W) 多通道 2D 浮点特征，供 MoveDecision 2D 模型或训练采集使用。"""
        c = [[[0.0 for _ in range(self.width)] for _ in range(self.height)] for _ in range(8)]
        for y in range(self.height):
            for x in range(self.width):
                cell = self.tiles[y][x]
                c[0][y][x] = 1.0 if cell.passable == "passable" else (0.4 if cell.passable == "conditional" else 0.0)
                c[1][y][x] = 1.0 if cell.collision else 0.0
                c[2][y][x] = 1.0 if cell.interaction_type != "none" else 0.0
                c[3][y][x] = min(1.0, len(cell.object_ids) * 0.5)
                c[4][y][x] = 1.0 if cell.destructible else 0.0
                c[5][y][x] = min(1.0, cell.break_cost / 5.0)
                c[6][y][x] = 1.0 if cell.dynamic_entity_id else 0.0
        px, py = self.player_pos
        if self.in_bounds(px, py):
            c[7][py][px] = 1.0
        if target_pos and self.in_bounds(target_pos[0], target_pos[1]):
            c[7][target_pos[1]][target_pos[0]] = 0.6
        return c


class EntityManager:
    """管理 NPC、怪物、动物等动态实体，接收 SMAPI 增量推送并同步到 MapManager。"""
    def __init__(self, map_manager: MapManager) -> None:
        self.map_manager = map_manager
        self.entities: Dict[str, DynamicEntity] = {}

    def update_entity(self, entity: DynamicEntity) -> None:
        old = self.entities.get(entity.id)
        if old and self.map_manager.in_bounds(*old.position):
            old_cell = self.map_manager.tiles[old.position[1]][old.position[0]]
            if old_cell.dynamic_entity_id == entity.id:
                old_cell.dynamic_entity_id = None
                old_cell.collision = any(
                    not self.map_manager.objects[oid].passable
                    for oid in old_cell.object_ids
                    if oid in self.map_manager.objects
                )
        self.entities[entity.id] = entity
        x, y = entity.position
        if self.map_manager.in_bounds(x, y):
            cell = self.map_manager.tiles[y][x]
            cell.dynamic_entity_id = entity.id
            cell.collision = True
            cell.passable = "blocked"
            cell.interaction_type = "attackable" if entity.hostile else "talkable"

    def remove_entity(self, entity_id: str) -> None:
        ent = self.entities.pop(entity_id, None)
        if ent and self.map_manager.in_bounds(*ent.position):
            cell = self.map_manager.tiles[ent.position[1]][ent.position[0]]
            if cell.dynamic_entity_id == entity_id:
                cell.dynamic_entity_id = None
