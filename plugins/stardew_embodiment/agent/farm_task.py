# -*- coding: utf-8 -*-
"""FarmTask：执行 LLM 选定的农田矩形（清草/开垦/播种/浇水/收获）。

原则（用户确认）：
- LLM 决定“种什么、种多大、在哪块地”；本地只按它给的 plot/rect 执行。
- 不预设每日种田脚本，不默认小块；10x10、8x8 都可以，按 limits 分批。
- 割草→开垦→播种用同一矩形，边缘整齐；不可挖格由 Mod 跳过并回报。
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from .executor_v2 import ExecResult, StardewExecutorV2
from .game_clock import clock_minutes, parse_clock
from .rest_client import StardewRestClient, StardewRestError
from .world_data import WorldData

DEFAULT_OPS = ("clear", "till", "plant")
LIMITS = {"clear": 60, "till": 80, "plant": 200, "water": 300, "harvest": 300}


@dataclass
class FarmTask:
    executor: StardewExecutorV2
    world: WorldData
    rest: StardewRestClient
    plan: Dict[str, Any] = field(default_factory=dict)
    progress: Optional[Any] = None
    end_clock: int = 0
    x1: int = 0
    y1: int = 0
    x2: int = 0
    y2: int = 0
    plot_id: str = ""
    seed: str = ""
    ops: List[str] = field(default_factory=list)
    op_index: int = 0
    batch_index: int = 0
    batches: List[Tuple[int, int, int, int]] = field(default_factory=list)
    done: bool = False
    stop_reason: str = ""
    last_action: str = ""
    _seeded: bool = False
    _batches_op: str = ""

    def __post_init__(self) -> None:
        self._resolve()

    # ---------------- 解析 ----------------
    def _resolve(self) -> None:
        plan = dict(self.plan or {})
        self.seed = str(plan.get("seed") or "").strip()
        if not self.seed:
            try:
                for it in ((self.rest.state().get("meta") or {}).get("inventory") or []):
                    if int(it.get("category") or 0) == -74 or "种子" in str(it.get("name") or "") or \
                            "Seed" in str(it.get("name") or ""):
                        if int(it.get("count") or 0) > 0:
                            self.seed = str(it.get("name") or "")
                            break
            except StardewRestError:
                pass
        ops = plan.get("ops") or plan.get("actions") or DEFAULT_OPS
        self.ops = [str(o).lower() for o in ops if str(o).lower() in ("clear", "till", "plant", "water", "harvest", "ship")]
        if not self.ops:
            self.ops = list(DEFAULT_OPS)
        rect = plan.get("rect")
        if isinstance(rect, (list, tuple)) and len(rect) >= 4:
            self.x1, self.y1, self.x2, self.y2 = (int(rect[0]), int(rect[1]), int(rect[2]), int(rect[3]))
        else:
            plot = None
            plots = []
            try:
                plots = self.world.farm_plots("Farm")
            except Exception:  # noqa: BLE001
                plots = []
            if self.plan.get("plot_id"):
                for p in plots:
                    if str(p.get("plot_id")) == str(self.plan.get("plot_id")):
                        plot = p
                        break
            if plot is None and plots:
                # 没有 plot_id 就选离农舍最近的够大的地；宽高默认取整块（LLM 会显式给）
                want = int(self.plan.get("width") or 0) * int(self.plan.get("height") or 0)
                for p in plots:
                    if not want or int(p.get("area") or 0) >= want:
                        plot = p
                        break
                plot = plot or plots[0]
            if plot is not None:
                self.plot_id = str(plot.get("plot_id") or "")
                self.x1, self.y1 = int(plot.get("x") or 0), int(plot.get("y") or 0)
                w = int(self.plan.get("width") or plot.get("width") or 0)
                h = int(self.plan.get("height") or plot.get("height") or 0)
                w = max(1, min(w, int(plot.get("width") or w)))
                h = max(1, min(h, int(plot.get("height") or h)))
                self.x2, self.y2 = self.x1 + w - 1, self.y1 + h - 1
        if self.x2 < self.x1:
            self.x1, self.x2 = self.x2, self.x1
        if self.y2 < self.y1:
            self.y1, self.y2 = self.y2, self.y1
        if not self.seed:
            self.seed = self._first_seed_name()
        if self.x1 == self.x2 and self.y1 == self.y2 and not self.plot_id:
            self.done = True
            self.stop_reason = "没有可用的农田地块"

    def _first_seed_name(self) -> str:
        try:
            meta = self.rest.state().get("meta") or {}
            for it in (meta.get("inventory") or []):
                if int(it.get("category") or 0) == -74 or "种子" in str(it.get("name") or ""):
                    return str(it.get("name") or "")
        except StardewRestError:
            pass
        return ""

    def brief(self) -> Dict[str, Any]:
        return {
            "kind": "farm",
            "plot_id": self.plot_id,
            "rect": [self.x1, self.y1, self.x2, self.y2],
            "width": self.x2 - self.x1 + 1,
            "height": self.y2 - self.y1 + 1,
            "seed": self.seed,
            "ops": list(self.ops),
            "op_index": self.op_index,
            "batch_index": self.batch_index,
            "done": self.done,
            "stop_reason": self.stop_reason,
        }

    def _say(self, text: str) -> None:
        if callable(self.progress):
            try:
                self.progress(str(text)[:160])
            except Exception:  # noqa: BLE001
                pass

    # ---------------- 分批 ----------------
    def _split(self, op: str) -> List[Tuple[int, int, int, int]]:
        cap = LIMITS.get(op, 60)
        width = self.x2 - self.x1 + 1
        height = self.y2 - self.y1 + 1
        if width * height <= cap:
            return [(self.x1, self.y1, self.x2, self.y2)]
        rows = max(1, cap // max(1, width))
        out = []
        y = self.y1
        while y <= self.y2:
            y2 = min(self.y2, y + rows - 1)
            out.append((self.x1, y, self.x2, y2))
            y = y2 + 1
        return out

    def _current_op(self) -> str:
        return self.ops[self.op_index] if self.op_index < len(self.ops) else ""

    def _prepare_batches(self) -> None:
        op = self._current_op()
        if op and (not self.batches or self._batches_op != op):
            self.batches = self._split(op)
            self.batch_index = 0
            self._batches_op = op

    # ---------------- 执行 ----------------
    def step(self) -> ExecResult:
        result = ExecResult(mode="farm_task")
        if self.done:
            result.ok = True
            result.message = f"农活结束：{self.stop_reason}"
            return result
        if self.end_clock:
            try:
                now = parse_clock((self.rest.state().get("meta", {}).get("game") or {}).get("time") or 600)
            except StardewRestError:
                now = 600
            if clock_minutes(now) >= clock_minutes(self.end_clock):
                self.done = True
                self.stop_reason = f"到时间窗截止（{self.end_clock // 100:02d}:{self.end_clock % 100:02d}）"
                result.ok = True
                result.message = self.stop_reason
                return result
        if self.op_index >= len(self.ops):
            self.done = True
            self.stop_reason = "所有农活步骤已执行"
            result.ok = True
            result.message = self.stop_reason
            return result
        # 农活坐标只在 Farm；人不在 Farm 时先真实走过去，绝不在 Town/矿洞按 Farm 坐标乱清。
        try:
            meta_now = (self.rest.state().get("meta") or {})
            loc_now = str(((meta_now.get("player") or {}).get("location") or ""))
        except StardewRestError:
            loc_now = "Farm"
        if loc_now and loc_now != "Farm":
            travel = getattr(self.executor, "_travel", None)
            if not callable(travel):
                self.done = True
                self.stop_reason = f"人在 {loc_now}，执行器不支持跨图到农场"
                result.ok = False
                result.message = self.stop_reason
                return result
            if not travel("Farm", result, self.progress):
                self.done = True
                self.stop_reason = f"到不了农场（当前 {loc_now}）：{result.message[:80]}"
                result.ok = False
                result.message = self.stop_reason
                return result
            result.ok = True
            result.action = "travel_farm"
            result.message = "已到农场，开始农活"
            return result
        self._prepare_batches()
        if self.batch_index >= len(self.batches):
            self.op_index += 1
            self.batches = []
            self.batch_index = 0
            result.ok = True
            result.message = f"完成 {self._current_op() or '农活'}，进入下一步"
            return result
        x1, y1, x2, y2 = self.batches[self.batch_index]
        op = self._current_op()
        before = {}
        try:
            before = dict((self.rest.state().get("meta") or {}).get("farm") or {})
        except StardewRestError:
            pass
        # 没草可割就跳过 clear，别把“本来就很干净”判成失败
        if op == "clear" and int(before.get("debris") or 0) <= 0:
            self.op_index += 1
            self.batches = []
            self.batch_index = 0
            result.ok = True
            result.message = "这块地没有草/石头，跳过 clear"
            return result
        cmd, args = "", {}
        if op == "clear":
            cmd, args = "clear_area", {"x1": x1, "y1": y1, "x2": x2, "y2": y2}
        elif op == "till":
            cmd, args = "till_area", {"x1": x1, "y1": y1, "x2": x2, "y2": y2}
        elif op == "plant":
            if not self.seed:
                self.done = True
                self.stop_reason = "背包里没有种子，先买种子"
                result.ok = False
                result.message = self.stop_reason
                return result
            cmd, args = "plant_seeds", {"seed": self.seed, "x1": x1, "y1": y1, "x2": x2, "y2": y2,
                                        "max": LIMITS["plant"]}
        elif op == "water":
            cmd, args = "water_crops", {"max": LIMITS["water"]}
        elif op == "harvest":
            cmd, args = "harvest_crops", {"max": LIMITS["harvest"]}
        elif op == "ship":
            item = str(self.plan.get("ship_item") or "")
            # ship 用 plan.ship_item；没给就发第一件非工具物品
            if not item:
                try:
                    meta = self.rest.state().get("meta") or {}
                    for it in (meta.get("inventory") or []):
                        if not it.get("is_tool") and int(it.get("count") or 0) > 0:
                            item = str(it.get("name") or "")
                            break
                except StardewRestError:
                    pass
            cmd, args = "ship_items", {"item": item}
        else:
            self.done = True
            self.stop_reason = f"未知农活 {op}"
            return result
        self._say(f"{op} {x1},{y1}->{x2},{y2}" + (f"（种子 {self.seed}）" if op == "plant" else ""))
        try:
            ack = self.executor._command(cmd, args, timeout=900.0)
        except StardewRestError as exc:
            result.message = str(exc)
            result.ok = False
            return result
        result.steps += 1
        result.action = cmd
        result.message = str(ack.get("result") or "")[:400]
        if not ack.get("ok"):
            self.done = True
            self.stop_reason = f"{op} 失败：{result.message}"
            result.ok = False
            return result
        # 这块地本来就没草/石：不是失败，直接进入下一步
        if op == "clear" and ("没有可以清理" in result.message or "清理了 0" in result.message):
            self.op_index += 1
            self.batches = []
            self.batch_index = 0
            result.ok = True
            result.message = result.message or "这块地没有可清理物，跳过 clear"
            return result
        # 哑成功：农场计数没变就不算完成
        try:
            after = dict((self.rest.state().get("meta") or {}).get("farm") or {})
        except StardewRestError:
            after = {}
        key = {"clear": "debris", "till": "empty_dirt", "plant": "empty_dirt",
               "water": "thirsty", "harvest": "ready"}.get(op)
        if key and before and after and int(before.get(key) or 0) == int(after.get(key) or 0):
            self.done = True
            self.stop_reason = f"{op} 返回成功但 {key} 没变化，可能没做到"
            result.ok = False
            result.message = self.stop_reason
            return result
        if op == "clear":
            self.executor._pickup_debris(radius=10, progress=self.progress)
        self.batch_index += 1
        if self.batch_index >= len(self.batches):
            self.op_index += 1
            self.batches = []
            self.batch_index = 0
        result.ok = True
        return result
