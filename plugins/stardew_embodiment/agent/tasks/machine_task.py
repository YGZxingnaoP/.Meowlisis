# -*- coding: utf-8 -*-
"""机器批处理：扫描当前地图的机器，逐个 MD 走过去交互收产物。

不在 Python 里猜配方；机器放料/取产物由游戏自己的 checkAction 决定。
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Set, Tuple

from ..execution.exec_types import ExecResult
from ..executor_v2 import StardewExecutorV2
from ..rest_client import StardewRestClient, StardewRestError
from ..world_data import WorldData

# Data/Machines 的 39 个机器（英文名，和 /world/location 的 objects.name 对齐）
MACHINE_NAMES = {
    "Bone Mill", "Cask", "Charcoal Kiln", "Loom", "Furnace", "Deconstructor", "Keg",
    "Preserves Jar", "Cheese Press", "Recycling Machine", "Mayonnaise Machine",
    "Oil Maker", "Incubator", "Ostrich Incubator", "Slime Incubator", "Slime Egg-Press",
    "Crystalarium", "Seed Maker", "Geode Crusher", "Wood Chipper", "Bee House",
    "Worm Bin", "Soda Machine", "Coffee Maker", "Solar Panel", "Lightning Rod",
    "Tapper", "Heavy Tapper", "Statue Of True Perfection", "Statue Of Endless Fortune",
    "Auto-Grabber", "Auto-Petter", "Mushroom Box", "Mini-Shipping Bin", "Coffee Maker",
    "Fish Smoker", "Bait And Tackle", "Heavy Furnace", "Anvil",
}


@dataclass
class MachineTask:
    executor: StardewExecutorV2
    world: WorldData
    rest: StardewRestClient
    progress: Optional[Any] = None
    item: str = ""
    done: bool = False
    stop_reason: str = ""
    _attempted: Set[Tuple[int, int]] = field(default_factory=set)

    def _say(self, text: str) -> None:
        if callable(self.progress):
            try:
                self.progress(str(text)[:160])
            except Exception:  # noqa: BLE001
                pass

    def _machines(self) -> List[Dict[str, Any]]:
        try:
            meta = self.rest.state().get("meta") or {}
            loc = str((meta.get("player") or {}).get("location") or "")
            payload = self.rest.location_cached(loc, 3.0) or {}
        except StardewRestError:
            return []
        out = []
        for o in payload.get("objects") or []:
            if str(o.get("name") or "") not in MACHINE_NAMES:
                continue
            try:
                x, y = int(o.get("x")), int(o.get("y"))
            except (TypeError, ValueError):
                continue
            if (x, y) in self._attempted:
                continue
            out.append({"name": str(o.get("name")), "x": x, "y": y})
        return out

    def step(self) -> ExecResult:
        result = ExecResult(mode="machine_task")
        if self.done:
            result.ok = True
            result.message = self.stop_reason
            return result
        machines = self._machines()
        if not machines:
            self.done = True
            self.stop_reason = "当前地图没有可交互机器"
            result.ok = True
            result.message = self.stop_reason
            return result
        me = self.executor._pos(self.executor._meta())
        machines.sort(key=lambda o: abs(o["x"] - me[0]) + abs(o["y"] - me[1]))
        m = machines[0]
        tile = (m["x"], m["y"])
        self._attempted.add(tile)
        self._say(f"机器 {m['name']} ({m['x']},{m['y']})，走过去收产物")
        stand = self.executor._adjacent_stand(
            str((self.rest.state().get("meta") or {}).get("player", {}).get("location") or ""), tile
        )
        if stand is None:
            result.message = f"{m['name']} 旁边没有可站格，跳过"
            result.ok = False
            return result
        if not self.executor._walk_to(stand, result, self.progress):
            result.message = f"走不到 {m['name']} 旁边：{result.message[:100]}"
            return result
        ack = self.executor._command("interact", {"x": m["x"], "y": m["y"],
                                                  **({"item": self.item} if self.item else {})}, timeout=60.0)
        result.steps += 1
        result.action = "machine_interact"
        result.message = f"{m['name']}：{str(ack.get('result') or '')[:240]}"
        result.ok = bool(ack.get("ok"))
        return result

    def brief(self) -> Dict[str, Any]:
        return {"kind": "machine", "attempted": len(self._attempted),
                "done": self.done, "stop_reason": self.stop_reason}
