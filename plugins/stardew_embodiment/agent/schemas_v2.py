"""Stardew Embodiment 数据契约（v3）。"""
from __future__ import annotations

import json
import time

from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional, Tuple

from .grounding.wt_taxonomy import LOCAL_PRIMITIVES, VALID_TARGET_KINDS

ResolutionMode = Literal[
    "exact_local_entity",
    "cross_map_known_entity",
    "search_candidates_unknown_location",
    "escalate_to_main_llm",
]

VALID_RESOLUTION_MODES = frozenset({
    "exact_local_entity",
    "cross_map_known_entity",
    "search_candidates_unknown_location",
    "escalate_to_main_llm",
})

GoalType = Literal[
    "location_activity",
    "entity_interaction",
    "area_exploration",
    "return_and_rest",
    "capability",
]

VALID_GOAL_TYPES = frozenset({
    "location_activity",
    "entity_interaction",
    "area_exploration",
    "return_and_rest",
    "capability",
})

MoveStrategy = Literal[
    "move_to_tile",
    "move_to_area",
    "track_entity",
    "cross_map_then_track",
    "cross_map_then_act",
    "none",
]

VALID_MOVE_STRATEGIES = frozenset({
    "move_to_tile",
    "move_to_area",
    "track_entity",
    "cross_map_then_track",
    "cross_map_then_act",
    "none",
})

ExecutionOwner = Literal["local_primitive", "escalate_main_llm"]

VALID_EXECUTION_OWNERS = frozenset({"local_primitive", "escalate_main_llm"})

LOCAL_SIMPLE_PRIMITIVES = LOCAL_PRIMITIVES

class ContractError(ValueError):
    """契约破坏：缺字段、类型错误、枚举越界。禁止调用方吞掉后继续执行。"""

@dataclass
class TargetHint:
    kind: str
    name: Optional[str] = None
    location_hint: str = "unknown"

    def __post_init__(self) -> None:
        """构造期校验契约字段，非法即抛 ContractError。"""
        if self.kind not in VALID_TARGET_KINDS:
            raise ContractError(f"target_hint.kind 非法: {self.kind!r}")
        if not isinstance(self.location_hint, str) or not self.location_hint.strip():
            raise ContractError("target_hint.location_hint 必须是非空字符串（未知请写 'unknown'）")

@dataclass
class MacroPlanStep:
    step_id: str
    intent_text: str
    goal_type: GoalType
    target_hint: TargetHint
    priority: int = 1
    stop_condition: str = "action_completed"
    status: str = "pending"
    params: Optional[Dict[str, Any]] = None

    def to_dict(self, include_runtime: bool = False) -> Dict[str, Any]:
        """序列化为纯 dict。"""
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
        return data

@dataclass
class MacroPlanResponse:
    mode: Literal["macro_plan", "complex_ui_action", "wait"]
    thought: str
    mood: str
    plan_steps: List[MacroPlanStep] = field(default_factory=list)
    complex_action: Optional[Dict[str, Any]] = None
    notes: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        """序列化为纯 dict。"""
        return asdict(self)

@dataclass
class SearchCandidate:
    map_name: str
    area_type: str
    target_tile: Optional[Tuple[int, int]] = None
    reason: str = ""
    confidence: float = 0.5

@dataclass
class DestinationSpec:
    map_name: str
    area_type: str
    target_tile: Optional[Tuple[int, int]] = None
    target_entity_id: Optional[str] = None
    entry_portal_id: Optional[str] = None
    search_candidates: List[SearchCandidate] = field(default_factory=list)

@dataclass
class ArrivalActionSpec:
    execution_owner: ExecutionOwner
    primitive_cmd: str = "none"
    primitive_args: Dict[str, Any] = field(default_factory=dict)
    repeat_budget: int = 1
    escalation_reason: str = ""

    def __post_init__(self) -> None:
        """构造期校验契约字段，非法即抛 ContractError。"""
        if self.execution_owner not in VALID_EXECUTION_OWNERS:
            raise ContractError(f"execution_owner 非法: {self.execution_owner!r}")
        if self.primitive_cmd not in LOCAL_SIMPLE_PRIMITIVES:
            raise ContractError(f"primitive_cmd 不在本地原语白名单: {self.primitive_cmd!r}")

@dataclass
class WTOutputV2:
    """WorldTranslator 严格输出契约。字段不设"乐观默认值"：构造方必须显式给出。"""

    schema_version: int
    map: str
    destination_resolution_mode: ResolutionMode
    semantic_intent: Dict[str, Any]
    destination: DestinationSpec
    move_strategy: MoveStrategy
    arrival_action: ArrivalActionSpec
    relevant_objects: List[Dict[str, Any]]
    dynamic_entities_summary: List[Dict[str, Any]]
    environment_summary: Dict[str, Any]
    needs_escalation: Dict[str, Any]

    def __post_init__(self) -> None:
        """构造期校验契约字段，非法即抛 ContractError。"""
        if self.schema_version != 3:
            raise ContractError(f"schema_version 必须为 3，实际 {self.schema_version!r}")
        if self.destination_resolution_mode not in VALID_RESOLUTION_MODES:
            raise ContractError(f"destination_resolution_mode 非法: {self.destination_resolution_mode!r}")
        if self.move_strategy not in VALID_MOVE_STRATEGIES:
            raise ContractError(f"move_strategy 非法: {self.move_strategy!r}")
        if self.environment_summary.get("target_accessibility") != "unknown":
            raise ContractError("environment_summary.target_accessibility 必须固定为 'unknown'")
        if not isinstance(self.needs_escalation, dict) or "required" not in self.needs_escalation:
            raise ContractError("needs_escalation 必须是含 required 的对象")

    def to_dict(self) -> Dict[str, Any]:
        """序列化为纯 dict。"""
        return asdict(self)

class RawAuditLogger:
    """记录原始 LLM / WT 输出与严格校验失败原因，供困难样本回流（绝不放行非法输出）。"""

    def __init__(self, log_path: Optional[Path] = None, max_records: int = 2000) -> None:
        self.log_path = log_path
        self.max_records = max_records
        self.records: List[Dict[str, Any]] = []

    def record(self, source: str, raw_text: str, valid: bool, errors: List[str], context_tag: str = "") -> None:
        item = {
            "ts": round(time.time(), 3),
            "source": source,
            "context_tag": context_tag,
            "valid": valid,
            "errors": list(errors),
            "raw_text": raw_text,
        }
        self.records.append(item)
        if len(self.records) > self.max_records:
            del self.records[: len(self.records) - self.max_records]
        if self.log_path is not None:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            with self.log_path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(item, ensure_ascii=False) + "\n")

def _require(cond: bool, errors: List[str], message: str) -> None:
    """把不满足的契约条件写入错误清单。"""
    if not cond:
        errors.append(message)

def parse_strict_macro_response(
    raw_text: str,
    audit: Optional[RawAuditLogger] = None,
    context_tag: str = "main_llm",
) -> Tuple[Optional[MacroPlanResponse], List[str]]:
    """严格反序列化主 LLM 输出：不做任何修补，不合规即返回 (None, errors)。"""
    errors: List[str] = []
    try:
        data = json.loads(raw_text)
    except Exception as exc:
        errors.append(f"JSON 解析失败: {type(exc).__name__}: {exc}")
        if audit:
            audit.record("main_llm", raw_text, False, errors, context_tag)
        return None, errors

    if not isinstance(data, dict):
        errors.append(f"顶层必须是 JSON Object，实际 {type(data).__name__}")
        if audit:
            audit.record("main_llm", raw_text, False, errors, context_tag)
        return None, errors

    allowed_top = {"mode", "thought", "mood", "plan_steps", "complex_action", "notes"}
    extra = set(data.keys()) - allowed_top
    _require(not extra, errors, f"禁止自造顶层字段: {sorted(extra)}")

    mode = data.get("mode")
    _require(mode in ("macro_plan", "complex_ui_action", "wait"), errors, f"非法 mode={mode!r}")

    thought = data.get("thought")
    _require(isinstance(thought, str) and len(thought.strip()) >= 2, errors, "缺少有效 thought")
    mood = data.get("mood")
    _require(isinstance(mood, str) and bool(mood.strip()), errors, "缺少有效 mood")

    steps_raw = data.get("plan_steps")
    _require(isinstance(steps_raw, list), errors, "plan_steps 必须是数组")
    if isinstance(steps_raw, list) and mode == "macro_plan":
        _require(len(steps_raw) > 0, errors, "mode=macro_plan 时 plan_steps 不能为空")

    if mode == "complex_ui_action":
        ca = data.get("complex_action")
        _require(isinstance(ca, dict) and bool(ca.get("cmd")), errors,
                 "mode=complex_ui_action 必须提供 complex_action.cmd")

    notes = data.get("notes")
    if notes is not None:
        _require(isinstance(notes, str), errors, "notes 必须是字符串或 null")

    parsed_steps: List[MacroPlanStep] = []
    if isinstance(steps_raw, list):
        for idx, st in enumerate(steps_raw):
            if not isinstance(st, dict):
                errors.append(f"plan_steps[{idx}] 必须是对象")
                continue
            step_id = st.get("step_id")
            _require(isinstance(step_id, str) and bool(step_id.strip()),
                     errors, f"plan_steps[{idx}].step_id 缺失（禁止本地编造 ID）")
            intent_text = st.get("intent_text")
            _require(isinstance(intent_text, str) and len(intent_text.strip()) >= 3,
                     errors, f"plan_steps[{idx}].intent_text 过短或缺失")
            goal_type = st.get("goal_type")
            _require(goal_type in VALID_GOAL_TYPES, errors,
                     f"plan_steps[{idx}].goal_type 非法: {goal_type!r}")
            hint = st.get("target_hint")
            if not isinstance(hint, dict):
                errors.append(f"plan_steps[{idx}].target_hint 必须是对象")
                continue
            kind = hint.get("kind")
            _require(kind in VALID_TARGET_KINDS, errors,
                     f"plan_steps[{idx}].target_hint.kind 非法: {kind!r}")
            location_hint = hint.get("location_hint")
            _require(isinstance(location_hint, str) and bool(location_hint.strip()),
                     errors, f"plan_steps[{idx}].target_hint.location_hint 缺失（未知请写 'unknown'）")
            name = hint.get("name")
            _require(name is None or isinstance(name, str), errors,
                     f"plan_steps[{idx}].target_hint.name 必须是字符串或 null")
            priority = st.get("priority")
            _require(isinstance(priority, int) and not isinstance(priority, bool),
                     errors, f"plan_steps[{idx}].priority 必须是整数: {priority!r}")
            stop_condition = st.get("stop_condition")
            _require(isinstance(stop_condition, str) and bool(stop_condition.strip()),
                     errors, f"plan_steps[{idx}].stop_condition 缺失")
            params = st.get("params")
            _require(params is None or isinstance(params, dict), errors,
                     f"plan_steps[{idx}].params 必须是对象或 null")
            if errors:
                continue
            try:
                parsed_steps.append(
                    MacroPlanStep(
                        step_id=str(step_id).strip(),
                        intent_text=str(intent_text).strip(),
                        goal_type=goal_type,
                        target_hint=TargetHint(
                            kind=str(kind),
                            name=name,
                            location_hint=str(location_hint).strip(),
                        ),
                        priority=int(priority),
                        stop_condition=str(stop_condition).strip(),
                        params=(dict(params) if isinstance(params, dict) else None),
                    )
                )
            except ContractError as exc:
                errors.append(f"plan_steps[{idx}]: {exc}")

    if errors:
        if audit:
            audit.record("main_llm", raw_text, False, errors, context_tag)
        return None, errors

    resp = MacroPlanResponse(
        mode=str(data["mode"]),
        thought=str(thought).strip(),
        mood=str(mood).strip(),
        plan_steps=parsed_steps,
        complex_action=data.get("complex_action"),
        notes=(str(notes)[:400] if isinstance(notes, str) else None),
    )
    if audit:
        audit.record("main_llm", raw_text, True, [], context_tag)
    return resp, []
