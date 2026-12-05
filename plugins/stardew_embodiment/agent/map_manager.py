# -*- coding: utf-8 -*-
"""
MapManager & EntityManager
严格规则：
- 模块之间不得私自篡改地图矩阵，所有地图更新由 MapManager 统一管理并通过事件通知订阅者。
- 以坐标作为基础索引，物体按独立 ID 关联，禁止因可交互属性覆盖不可通行属性。
"""
from __future__ import annotations

import json
from pathlib import Path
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
        self.export_root: Optional[Path] = None
        self.warps: List[Dict[str, Any]] = []
        self._loaded_name = ""
        self._mine_index: Optional[Dict[str, Path]] = None
        self.base_collision: List[List[bool]] = [[False] * width for _ in range(height)]
        self.entity_hostility: Dict[str, bool] = {}

    def subscribe(self, callback: Callable[[Dict[str, Any]], None]) -> None:
        self._listeners.append(callback)

    def _emit_change(self, event: Dict[str, Any]) -> None:
        self.version += 1
        event["map_version"] = self.version
        self.change_history.append(event)
        for cb in list(self._listeners):
            cb(event)

    def ensure_map(self, name: str) -> bool:
        """按地点名加载真实导出地图；找不到导出文件时保留当前网格，不伪造。"""
        name = str(name or "")
        if not name or name == self._loaded_name or self.export_root is None:
            return name == self._loaded_name
        safe = name.replace("\\", "/").replace("/", "__")
        path = Path(self.export_root) / "maps" / f"{safe}.json"
        if not path.is_file():
            if self._mine_index is None:
                self._mine_index = {}
                for mine_path in sorted((Path(self.export_root) / "mines").glob("level_*.json")):
                    try:
                        payload = json.loads(mine_path.read_text(encoding="utf-8"))
                        loc = payload.get("location") or {}
                        mine_name = str(loc.get("name") or "")
                        if mine_name:
                            self._mine_index[mine_name] = mine_path
                    except Exception:  # noqa: BLE001
                        continue
            path = self._mine_index.get(name, path)
        if not path.is_file():
            return False
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            loc = payload.get("location") or {}
            self.apply_location_dump(loc)
            return True
        except Exception:  # noqa: BLE001
            return False

    def _reset_grid(self, width: int, height: int) -> None:
        """切换到新地点时彻底重建网格。

        旧实现保留上一张地图的物体再叠加新图，导致 Farm→FarmHouse 后农舍里
        混入 Farm 的树/石头/杂草，A* 与模型都会把真实可走的路判成死路。
        """
        width, height = max(1, int(width)), max(1, int(height))
        self.width, self.height = width, height
        self.tiles = [[TileCell(x=x, y=y) for x in range(width)] for y in range(height)]
        self.objects.clear()
        self.warps = []
        self.base_collision = [[False] * width for _ in range(height)]

    def reload_current(self) -> bool:
        """动作（砍树/砸石/收作物）改变地图后，强制从游戏导出重新载入当前地点。"""
        self._loaded_name = ""
        return self.ensure_map(self.map_name)

    def apply_location_dump(self, loc: Dict[str, Any]) -> None:
        width = int(loc.get("width") or 0)
        height = int(loc.get("height") or 0)
        if width <= 0 or height <= 0:
            return
        self.map_name = str(loc.get("name") or self.map_name)
        self._reset_grid(width, height)
        self.warps = list(loc.get("warps") or [])
        self._loaded_name = self.map_name

        passability = loc.get("passability") or []
        for y in range(min(height, len(passability))):
            row = passability[y] or []
            for x in range(min(width, len(row))):
                cell = self.tiles[y][x]
                info = row[x] or {}
                # 踩上去会触发 Warp 的格子：对寻路而言等于不可停留，除非它同时是门。
                # 这是游戏导出的 touch_warp 标志，不是 Python 猜测。
                cell.touch_warp = bool(info.get("touch_warp"))
                cell.closed_door = bool(info.get("closed_door"))
                if cell.touch_warp:
                    cell.passable = "blocked"
                    cell.collision = True
                elif cell.closed_door:
                    # 关着的室内门可以被真实 Mod 的 move_to 打开；标成条件通行。
                    cell.passable = "conditional"
                    cell.collision = False
                    cell.interaction_type = "door"
                elif bool(info.get("passable")):
                    cell.passable = "passable"
                    cell.collision = False
                else:
                    cell.passable = "blocked"
                    cell.collision = True
        self.base_collision = [[cell.collision for cell in row] for row in self.tiles]

        def add_object(oid: str, otype: str, display: str, x: int, y: int, destructible: bool = False,
                       break_cost: int = 0, interactable: bool = True, state: str = "intact") -> None:
            if not self.in_bounds(x, y):
                return
            cell = self.tiles[y][x]
            obj = WorldObject(
                id=oid,
                type=otype,
                name=display,
                position=(x, y),
                state=state,
                interactable=interactable,
                passable=not cell.collision,
                destructible=destructible,
                break_cost=break_cost,
            )
            self.objects[oid] = obj
            if oid not in cell.object_ids:
                cell.object_ids.append(oid)
            if interactable:
                cell.interaction_type = "breakable" if destructible else "operable"
            if destructible:
                cell.destructible = True
                cell.break_cost = max(cell.break_cost, break_cost)
                if cell.collision:
                    cell.passable = "conditional"

        for obj in list(loc.get("objects") or []):
            x, y = int(obj.get("x") or 0), int(obj.get("y") or 0)
            raw_name = str(obj.get("name") or "")
            name = str(obj.get("display") or raw_name)
            name_l = raw_name.lower()
            otype = "object"
            destructible, break_cost = False, 0
            if "weeds" in name_l:
                otype, destructible, break_cost = "weed", True, 1
            elif "stone" in name_l or "boulder" in name_l or "rock" in name_l:
                otype, destructible, break_cost = "stone", True, 2
            elif "twig" in name_l or "branch" in name_l:
                otype, destructible, break_cost = "twig", True, 1
            elif bool(obj.get("is_spawned_object")):
                otype = "forage"
            state = "ready" if obj.get("ready_for_harvest") else (
                "available" if obj.get("is_spawned_object") else "intact"
            )
            oid = f"obj:{x}:{y}:{obj.get('item_id') or obj.get('qualified_id') or raw_name}"
            add_object(oid, otype, name, x, y, destructible=destructible, break_cost=break_cost, state=state)

        for tf in list(loc.get("terrain_features") or []):
            x, y = int(tf.get("x") or 0), int(tf.get("y") or 0)
            kind = str(tf.get("type") or "")
            if kind == "Tree":
                growth = int(tf.get("growth") or 0)
                stump = bool(tf.get("stump"))
                cost = 1 if stump or growth <= 2 else 3
                state = "stump" if stump else ("mature" if growth >= 3 else "sapling")
                add_object(f"tree:{x}:{y}", "tree", "树", x, y, destructible=True, break_cost=cost, state=state)
            elif kind == "HoeDirt":
                crop = tf.get("crop") or {}
                if crop:
                    state = "dead" if crop.get("dead") else ("mature" if crop.get("ready") else "growing")
                    add_object(f"crop:{x}:{y}", "crop", "作物", x, y, interactable=True, state=state)
                else:
                    add_object(f"dirt:{x}:{y}", "dirt", "耕地", x, y, interactable=True, state="tilled")
            elif kind in ("Grass", "Bush"):
                add_object(f"{kind.lower()}:{x}:{y}", kind.lower(), kind, x, y,
                           destructible=True, break_cost=1)

        for rc in list(loc.get("resource_clumps") or []):
            x, y = int(rc.get("x") or 0), int(rc.get("y") or 0)
            add_object(f"clump:{x}:{y}", "resource_clump", str(rc.get("type") or "Rock"), x, y,
                       destructible=True, break_cost=3)

        for b in list(loc.get("buildings") or []):
            x, y = int(b.get("x") or 0), int(b.get("y") or 0)
            btype = str(b.get("type") or "Building")
            add_object(f"building:{x}:{y}", "shipping_bin" if "shipping" in btype.lower() else "building",
                       btype, x, y, interactable=True)

        for f in list(loc.get("furniture") or []):
            x, y = int(f.get("x") or 0), int(f.get("y") or 0)
            add_object(f"furniture:{x}:{y}", "furniture", str(f.get("display") or f.get("name") or "家具"),
                       x, y, interactable=True)

        for tp in list(loc.get("tile_properties") or []):
            props = tp.get("props") or {}
            action = str(props.get("Action") or "")
            touch = str(props.get("TouchAction") or "")
            raw = action or touch
            if not raw:
                continue
            head = raw.split(" ")[0] if raw else ""
            if head in ("Warp", "MagicWarp") and not action:
                continue
            x, y = int(tp.get("x") or 0), int(tp.get("y") or 0)
            otype = "door" if ("Door" in head or head in ("Warp", "LockedDoorWarp", "WarpCommunityCenter")) else "tile_action"
            add_object(f"tile:{x}:{y}:{head or 'action'}", otype, raw[:80], x, y, interactable=True)

    def resize(self, width: int, height: int) -> None:
        """按真实地图尺寸重建网格。

        尺寸变化只应发生在“没有该地图导出文件”的兜底路径；此时旧地点的
        物体/碰撞不能带进新地点，否则就是伪造地图数据。
        """
        width, height = max(1, int(width)), max(1, int(height))
        if (width, height) == (self.width, self.height):
            return
        self._reset_grid(width, height)
        self._emit_change({"type": "map_resize", "size": [width, height]})

    def recompute_cell(self, x: int, y: int) -> None:
        """按真实基础碰撞 + 残余物体 + 动态实体重新聚合一格。

        动态实体离开某格时必须恢复该格原有物体碰撞，不能只恢复地形碰撞，
        否则 NPC 踩过树/石头后会把那格永久变成可走。
        """
        if not self.in_bounds(x, y):
            return
        cell = self.tiles[y][x]
        base = False
        if 0 <= y < len(self.base_collision) and 0 <= x < len(self.base_collision[y]):
            base = bool(self.base_collision[y][x])
        obj_collision = any(
            not self.objects[oid].passable
            for oid in cell.object_ids
            if oid in self.objects
        )
        dynamic = cell.dynamic_entity_id is not None
        cell.collision = bool(base or obj_collision or dynamic)
        if cell.collision:
            cell.passable = "conditional" if cell.destructible else "blocked"
        else:
            cell.passable = "conditional" if cell.closed_door else "passable"
        if cell.dynamic_entity_id:
            hostile = bool(self.entity_hostility.get(cell.dynamic_entity_id))
            cell.interaction_type = "attackable" if hostile else "talkable"
            return
        if any(self.objects[oid].destructible for oid in cell.object_ids if oid in self.objects):
            cell.interaction_type = "breakable"
        elif cell.closed_door:
            cell.interaction_type = "door"
        elif any(self.objects[oid].interactable for oid in cell.object_ids if oid in self.objects):
            cell.interaction_type = "operable"
        else:
            cell.interaction_type = "none"

    def safe_reset_tile(self, x: int, y: int, radius: int = 6) -> Tuple[int, int]:
        """找当前格附近真正可站、没有动态实体占用的格；用于卡死后同格 warp 重置。"""
        if self.in_bounds(x, y):
            cell = self.tiles[y][x]
            if not cell.collision and not cell.dynamic_entity_id:
                return x, y
        for r in range(1, max(1, radius) + 1):
            for dy in range(-r, r + 1):
                for dx in range(-r, r + 1):
                    if max(abs(dx), abs(dy)) != r:
                        continue
                    nx, ny = x + dx, y + dy
                    if not self.in_bounds(nx, ny):
                        continue
                    cell = self.tiles[ny][nx]
                    if not cell.collision and not cell.dynamic_entity_id:
                        return nx, ny
        return x, y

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
        cell.destructible = any(o.destructible for o in remaining)
        cell.break_cost = max((o.break_cost for o in remaining), default=0)
        self.recompute_cell(x, y)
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
                self.map_manager.recompute_cell(*old.position)
        self.entities[entity.id] = entity
        self.map_manager.entity_hostility[entity.id] = bool(entity.hostile)
        x, y = entity.position
        if self.map_manager.in_bounds(x, y):
            cell = self.map_manager.tiles[y][x]
            cell.dynamic_entity_id = entity.id
            self.map_manager.recompute_cell(x, y)

    def remove_entity(self, entity_id: str) -> None:
        ent = self.entities.pop(entity_id, None)
        self.map_manager.entity_hostility.pop(entity_id, None)
        if ent and self.map_manager.in_bounds(*ent.position):
            cell = self.map_manager.tiles[ent.position[1]][ent.position[0]]
            if cell.dynamic_entity_id == entity_id:
                cell.dynamic_entity_id = None
                self.map_manager.recompute_cell(*ent.position)
