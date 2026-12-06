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

# 明确需要主 LLM 接管的复杂交互界面（绝不交由本地 1.7B 擅自乱点）
COMPLEX_UI_TYPES = frozenset({
    "DialogueBox",
    "ShopMenu",
    "NamingMenu",
    "CarpenterMenu",
    "FestivalQuestion",
    "ShippingMenu",
})

# 到达目标点后允许本地执行器自动调用的简单原语（仍属于既有 52 个 Mod 原语）
LOCAL_SIMPLE_PRIMITIVES = frozenset({
    "fish",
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
    "explore",
    "ship_item",
    "pickup",
    "sleep",
    "none",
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

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class MacroPlanResponse:
    mode: Literal["macro_plan", "complex_ui_action", "wait"]
    thought: str
    mood: str
    plan_steps: List[MacroPlanStep] = field(default_factory=list)
    complex_action: Optional[Dict[str, Any]] = None  # 仅 complex_ui_action 模式使用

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


@dataclass
class MoveDecisionTaskV2:
    """MoveDecision v3 运动控制任务契约：显式区分目标连接点与禁止误踩的非目标 Warp。"""
    schema_version: int = 2
    task_id: str = ""
    action: Literal["move_to_tile", "move_to_area", "track_entity", "cross_map_portal"] = "move_to_tile"
    destination_map: str = ""
    target_id: str = ""
    target_pos: Tuple[int, int] = (0, 0)
    area_tiles: List[Tuple[int, int]] = field(default_factory=list)
    target_portal: Optional[Tuple[int, int]] = None       # Ch8: 本次明确要踩入的门/Warp/梯子
    avoid_portals: List[Tuple[int, int]] = field(default_factory=list)  # Ch9: 沿途严禁误踩的非目标连接点
    lookahead_radius: int = 6                              # Ch7: 局部前瞻路标半径（根治 >6 格失明）
    allow_destroy_obstacles: bool = False
    max_break_cost: int = 0
    on_arrival_primitive: Optional[Dict[str, Any]] = None
    fallback_candidates: List[Dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


# ===== 严格 JSON Schema 定义（用于主 LLM response_format & 本地 llama-server GBNF/json_schema） =====
MAIN_LLM_MACRO_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["mode", "thought", "mood", "plan_steps"],
    "properties": {
        "mode": {"type": "string", "enum": ["macro_plan", "complex_ui_action", "wait"]},
        "thought": {"type": "string", "minLength": 2, "maxLength": 260},
        "mood": {"type": "string", "minLength": 1, "maxLength": 40},
        "plan_steps": {
            "type": "array",
            "maxItems": 5,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["step_id", "intent_text", "goal_type", "target_hint"],
                "properties": {
                    "step_id": {"type": "string"},
                    "intent_text": {"type": "string", "minLength": 3, "maxLength": 120},
                    "goal_type": {
                        "type": "string",
                        "enum": ["location_activity", "entity_interaction", "area_exploration", "return_and_rest"],
                    },
                    "target_hint": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["kind", "location_hint"],
                        "properties": {
                            "kind": {"type": "string"},
                            "name": {"type": ["string", "null"]},
                            "location_hint": {"type": "string"},
                        },
                    },
                    "priority": {"type": "integer", "minimum": 1, "maximum": 5},
                    "stop_condition": {"type": "string"},
                },
            },
        },
        "complex_action": {
            "type": ["object", "null"],
            "properties": {
                "cmd": {"type": "string"},
                "args": {"type": "object"},
            },
        },
    },
}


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
        allowed_top = {"mode", "thought", "mood", "plan_steps", "complex_action"}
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
                if goal_type not in ("location_activity", "entity_interaction", "area_exploration", "return_and_rest"):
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
    )
    if audit:
        audit.record("main_llm", raw_text, True, [], context_tag)
    return resp, []
