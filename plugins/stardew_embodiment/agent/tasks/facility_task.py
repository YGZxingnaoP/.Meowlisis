# -*- coding: utf-8 -*-
"""设施批处理：信箱、任务板、电视、矿车、垃圾桶等地图 Action。

按 label 从真实 tile_properties 里找目标，逐个 MD 走过去 interact；
一旦打开界面就停下，把界面交给 controller 的 UI 层，不在 task 里猜选项。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from ..execution.exec_types import ExecResult
from ..executor_v2 import StardewExecutorV2
from ..rest_client import StardewRestClient, StardewRestError
from ..world_data import WorldData


@dataclass
class FacilityTask:
    executor: StardewExecutorV2
    world: WorldData
    rest: StardewRestClient
    action_key: str = ""
    progress: Optional[Any] = None
    done: bool = False
    stop_reason: str = ""
    _attempted: set = field(default_factory=set)

    def _say(self, text: str) -> None:
        if callable(self.progress):
            try:
                self.progress(str(text)[:160])
            except Exception:  # noqa: BLE001
                pass

    def _targets(self) -> List[Dict[str, Any]]:
        try:
            meta = self.rest.state().get("meta") or {}
            loc = str((meta.get("player") or {}).get("location") or "")
            payload = self.rest.location_cached(loc, 3.0) or {}
        except StardewRestError:
            return []
        key = str(self.action_key or "").lower()
        out: List[Dict[str, Any]] = []
        for t in payload.get("tile_properties") or []:
            props = t.get("props") or {}
            for field_name in ("Action", "TouchAction"):
                action = str(props.get(field_name) or "").strip()
                if not action:
                    continue
                if key and key not in action.lower():
                    continue
                try:
                    x, y = int(t.get("x")), int(t.get("y"))
                except (TypeError, ValueError):
                    continue
                if (x, y) in self._attempted:
                    continue
                out.append({"x": x, "y": y, "action": action, "field": field_name})
        return out

    def step(self) -> ExecResult:
        result = ExecResult(mode="facility_task")
        if self.done:
            result.ok = True
            result.message = self.stop_reason
            return result
        try:
            menu = (self.rest.state().get("meta") or {}).get("menu") or {}
        except StardewRestError:
            menu = {}
        if menu.get("type"):
            self.done = True
            self.stop_reason = f"设施打开了界面 {menu.get('type')}，交给 UI 层"
            result.ok = True
            result.message = self.stop_reason
            return result
        targets = self._targets()
        if not targets:
            self.done = True
            self.stop_reason = f"当前地图没有匹配 {self.action_key or '任意'} 的设施"
            result.ok = True
            result.message = self.stop_reason
            return result
        me = self.executor._pos(self.executor._meta())
        targets.sort(key=lambda t: abs(t["x"] - me[0]) + abs(t["y"] - me[1]))
        t = targets[0]
        self._attempted.add((t["x"], t["y"]))
        self._say(f"设施 {t['action'][:60]} ({t['x']},{t['y']})")
        ok = self.executor.interact_at((t["x"], t["y"]), result, self.progress)
        result.steps += 1
        result.action = "facility_interact"
        if not ok:
            result.ok = False
            result.message = result.message or f"设施 {t['action'][:60]} 交互失败"
            return result
        try:
            menu2 = (self.rest.state().get("meta") or {}).get("menu") or {}
        except StardewRestError:
            menu2 = {}
        if menu2.get("type"):
            self.done = True
            self.stop_reason = f"已打开 {menu2.get('type')}，交给 UI 层"
        result.ok = True
        return result

    def brief(self) -> Dict[str, Any]:
        return {"kind": "facility", "action_key": self.action_key,
                "attempted": len(self._attempted), "done": self.done,
                "stop_reason": self.stop_reason}
