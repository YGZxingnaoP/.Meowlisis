# -*- coding: utf-8 -*-
"""
Stardew Embodiment v2 严格数据契约（Schemas v2）
核心原则：
1. 禁止用静默 normalization 掩盖主 LLM 或 WT 的畸形字段；
   所有非法输出必须写入 raw_audit_jsonl 诊断日志并拒绝放行。
2. 主 LLM 必须输出带明确行动指向的 MacroPlanStep（如「去找到小猫并摸摸它」），
   允许 location_hint="unknown"，严禁主 LLM 编造具体网格坐标。
3. WorldTranslator v2 显式输出四态 destination_resolution_mode，
   彻底覆盖“去向明确”与“去向不明动态实体追踪（宠物/NPC）”。
"""
from __future__ import annotations

import json
import time

from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional, Tuple

ResolutionMode = Literal[
    "exact_local_entity",
    "cross_map_known_entity",
    "search_candidates_unknown_location",
    "escalate_to_main_llm",
]

GoalType = Literal[
    "location_activity",
    "entity_interaction",
    "area_exploration",
    "return_and_rest",
    "capability",
]

MoveStrategy = Literal[
    "move_to_tile",
    "move_to_area",
    "track_entity",
    "cross_map_then_track",
    "cross_map_then_act",
    "none",
]

ExecutionOwner = Literal["local_primitive", "escalate_main_llm"]

# 到达目标点后允许本地执行器自动调用的简单原语（仍属于既有 52 个 Mod 原语）
LOCAL_SIMPLE_PRIMITIVES = frozenset({
    "fish",
    "refill_can",
    "water_crops",
    "harvest",
    "interact",
    "pet_animal",
    "collect_forage",
    "use_tool",
    "chop_tree",
    "mine_rock",
    "enter_mine",
    "descend_mine",
    "explore_mine",
    "explore",
    "ship_item",
    "ship_items",
    "pickup",
    "sleep",
    # "none" 保留为合法标记：由 _repair_output 的终局规则负责把它转成 escalate，
    # 这样纯到达步骤（exploration + move_strategy）不会被误判成非法。
    "none",
    "store_items",
    "tidy_backpack",
    "sell",
    "clear_area",
    "till_area",
    "plant_seeds",
    "take_items",
    "watch_tv",
    "tidy",
})


@dataclass
class TargetHint:
    kind: str  # pet | npc | animal | water_shore | mine | shop | crop | forage | festival | home
    name: Optional[str] = None
    location_hint: str = "unknown"  # 主 LLM 允许诚实填 "unknown"，严禁瞎编坐标


@dataclass
class MacroPlanStep:
    step_id: str
    intent_text: str  # 必须带清晰动词+对象，如「去找到小猫并摸摸它」
    goal_type: GoalType
    target_hint: TargetHint
    priority: int = 1
    stop_condition: str = "action_completed"
    status: str = "pending"  # pending | active | completed | escalated | skipped
    # 运行时扩展参数（农田矩形/矿洞 session/时间窗等），绝不喂给 WT。
    # WT 只认它训练时见过的 7 个字段，见 to_dict()。
    params: Optional[Dict[str, Any]] = None
    # 旧版契约字段，仅为兼容旧脚本保留；运行时不再读取，也不进 WT 输入。
    arrive_primitive: Optional[str] = None
    arrive_args: Optional[Dict[str, Any]] = None

    def to_dict(self, include_runtime: bool = False) -> Dict[str, Any]:
        """返回 WT 训练输入同构的 macro_step。

        训练样本的字段固定为 step_id/intent_text/goal_type/target_hint/
        priority/stop_condition/status；params 与旧 arrive_* 只在面板/调试时输出。
        """
        data: Dict[str, Any] = {
            "step_id": self.step_id,
            "intent_text": self.intent_text,
            "goal_type": self.goal_type,
            "target_hint": asdict(self.target_hint),
            "priority": self.priority,
            "stop_condition": self.stop_condition,
            "status": self.status,
        }
        if include_runtime:
            data["params"] = dict(self.params or {})
            data["arrive_primitive"] = self.arrive_primitive
            data["arrive_args"] = self.arrive_args
        return data


@dataclass
class MacroPlanResponse:
    mode: Literal["macro_plan", "complex_ui_action", "wait"]
    thought: str
    mood: str
    plan_steps: List[MacroPlanStep] = field(default_factory=list)
    complex_action: Optional[Dict[str, Any]] = None  # 旧版界面契约，保留兼容
    todos: Optional[List[Dict[str, Any]]] = None  # 记事本增量（可选）
    notes: Optional[str] = None  # LLM 自己写的记事本短记（价格猜测、结论等）

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class SearchCandidate:
    map_name: str
    area_type: str  # pet_courtyard | farmhouse_interior | npc_schedule_spot | fishable_shore | mine_entrance ...
    target_tile: Optional[Tuple[int, int]] = None
    reason: str = ""
    confidence: float = 0.5


@dataclass
class DestinationSpec:
    map_name: str
    area_type: str
    target_tile: Optional[Tuple[int, int]] = None
    target_entity_id: Optional[str] = None
    entry_portal_id: Optional[str] = None  # 跨图需要穿过的门/Warp ID
    search_candidates: List[SearchCandidate] = field(default_factory=list)


@dataclass
class ArrivalActionSpec:
    execution_owner: ExecutionOwner
    primitive_cmd: str = "none"
    primitive_args: Dict[str, Any] = field(default_factory=dict)
    repeat_budget: int = 1
    escalation_reason: str = ""


@dataclass
class WTOutputV2:
    """WorldTranslator v2 严格输出契约（兼容 v1 环境感知字段 + 新增语义接地与原语编排）。"""
    schema_version: int
    map: str
    destination_resolution_mode: ResolutionMode
    semantic_intent: Dict[str, Any]
    destination: DestinationSpec
    move_strategy: MoveStrategy
    arrival_action: ArrivalActionSpec
    relevant_objects: List[Dict[str, Any]] = field(default_factory=list)
    dynamic_entities_summary: List[Dict[str, Any]] = field(default_factory=list)
    environment_summary: Dict[str, Any] = field(
        default_factory=lambda: {"nearby_obstacles": 0, "target_accessibility": "unknown"}
    )
    needs_escalation: Dict[str, Any] = field(
        default_factory=lambda: {"required": False, "reason": ""}
    )

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


class RawAuditLogger:
    """记录原始 LLM / WT 输出与严格校验失败原因，供后续困难样本挖掘（绝不做静默兜底放行）。"""

    def __init__(self, log_path: Optional[Path] = None) -> None:
        self.log_path = log_path
        self.records: List[Dict[str, Any]] = []

    def record(self, source: str, raw_text: str, valid: bool, errors: List[str], context_tag: str = "") -> None:
        item = {
            "ts": round(time.time(), 3),
            "source": source,
            "context_tag": context_tag,
            "valid": valid,
            "errors": errors,
            "raw_text": raw_text[:4000],
        }
        self.records.append(item)
        if self.log_path is not None:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            with self.log_path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(item, ensure_ascii=False) + "\n")


def parse_strict_macro_response(
    raw_text: str,
    audit: Optional[RawAuditLogger] = None,
    context_tag: str = "main_llm",
) -> Tuple[Optional[MacroPlanResponse], List[str]]:
    """
    严格反序列化主 LLM 输出：
    - 严禁静默修补扁平 action 或畸形 move_task；
    - 若不合规，完整记录原始文本和错误清单后返回 (None, errors)。
    """
    errors: List[str] = []
    try:
        data = json.loads(raw_text)
    except Exception as exc:
        errors.append(f"JSON 解析失败: {exc}")
        if audit:
            audit.record("main_llm", raw_text, False, errors, context_tag)
        return None, errors

    if not isinstance(data, dict):
        errors.append("顶层必须是 JSON Object")
    else:
        allowed_top = {"mode", "thought", "mood", "plan_steps", "complex_action", "todos", "notes"}
        extra = set(data.keys()) - allowed_top
        if extra:
            errors.append(f"禁止自造顶层字段（疑似旧版畸形扁平输出）: {sorted(extra)}")
        mode = data.get("mode")
        if mode not in ("macro_plan", "complex_ui_action", "wait"):
            errors.append(f"非法 mode={mode!r}")
        if not isinstance(data.get("thought"), str) or len(data["thought"].strip()) < 2:
            errors.append("缺少有效 thought")
        if not isinstance(data.get("mood"), str) or not data["mood"].strip():
            errors.append("缺少有效 mood")
        steps_raw = data.get("plan_steps")
        if not isinstance(steps_raw, list):
            errors.append("plan_steps 必须是数组")
        elif mode == "macro_plan" and len(steps_raw) == 0:
            errors.append("mode=macro_plan 时 plan_steps 不能为空")
        if mode == "complex_ui_action":
            ca = data.get("complex_action")
            if not isinstance(ca, dict) or not ca.get("cmd"):
                errors.append("mode=complex_ui_action 必须提供 complex_action.cmd")
        todos_raw = data.get("todos")
        if todos_raw is not None and not isinstance(todos_raw, list):
            errors.append("todos 必须是数组或 null")

        parsed_steps: List[MacroPlanStep] = []
        if isinstance(steps_raw, list):
            for idx, st in enumerate(steps_raw):
                if not isinstance(st, dict):
                    errors.append(f"plan_steps[{idx}] 必须是对象")
                    continue
                intent_text = str(st.get("intent_text") or "").strip()
                goal_type = st.get("goal_type")
                hint = st.get("target_hint")
                if len(intent_text) < 3:
                    errors.append(f"plan_steps[{idx}].intent_text 过短或缺失")
                if goal_type not in ("location_activity", "entity_interaction", "area_exploration",
                                     "return_and_rest", "capability"):
                    errors.append(f"plan_steps[{idx}].goal_type 非法: {goal_type!r}")
                if not isinstance(hint, dict) or not hint.get("kind") or "location_hint" not in hint:
                    errors.append(f"plan_steps[{idx}].target_hint 缺少 kind 或 location_hint")
                else:
                    try:
                        priority = int(st.get("priority") or 1)
                    except (TypeError, ValueError):
                        priority = 1
                        errors.append(f"plan_steps[{idx}].priority 不是整数: {st.get('priority')!r}")
                    parsed_steps.append(
                        MacroPlanStep(
                            step_id=str(st.get("step_id") or f"step_{idx + 1}"),
                            intent_text=intent_text,
                            goal_type=goal_type,
                            target_hint=TargetHint(
                                kind=str(hint["kind"]),
                                name=hint.get("name"),
                                location_hint=str(hint.get("location_hint") or "unknown"),
                            ),
                            priority=priority,
                            stop_condition=str(st.get("stop_condition") or "action_completed"),
                            params=(st.get("params") if isinstance(st.get("params"), dict) else None),
                        )
                    )

    if errors:
        if audit:
            audit.record("main_llm", raw_text, False, errors, context_tag)
        return None, errors

    resp = MacroPlanResponse(
        mode=data["mode"],
        thought=data["thought"].strip(),
        mood=data["mood"].strip(),
        plan_steps=parsed_steps,
        complex_action=data.get("complex_action"),
        todos=(data.get("todos") if isinstance(data.get("todos"), list) else None),
        notes=(str(data.get("notes"))[:400] if isinstance(data.get("notes"), str) else None),
    )
    if audit:
        audit.record("main_llm", raw_text, True, [], context_tag)
    return resp, []
