# -*- coding: utf-8 -*-
"""
星露谷数字人插件统一数据协议 (对齐 Sandbox Digital Human V1.0)
严格原则：
1. Tile 支持多属性并存，物体按独立 ID 索引，绝不因 interactable 覆盖 passable/collision。
2. WorldTranslator 仅输出筛选后的结构化 JSON，不推断路径可达性（未知填 "unknown"）。
3. MoveDecision 仅接收明确移动与授权基础输入任务，不拥有独立游戏目标。
"""
from __future__ import annotations

from dataclasses import dataclass, field, asdict
from typing import Any, Dict, List, Literal, Optional, Tuple


PassableState = Literal["passable", "blocked", "conditional"]
FailureReason = Literal[
    "target_missing", "unreachable", "blocked", "input_failed", "target_changed"
]


@dataclass
class WorldObject:
    id: str
    type: str
    name: str
    position: Tuple[int, int]
    state: str = "intact"
    interactable: bool = False
    passable: bool = False
    destructible: bool = False
    break_cost: int = 0
    required_tool: Optional[str] = None


@dataclass
class DynamicEntity:
    id: str
    kind: Literal["npc", "monster", "animal"]
    name: str
    position: Tuple[int, int]
    velocity: Tuple[int, int] = (0, 0)
    state: str = "wandering"
    interactable: bool = True
    hostile: bool = False


@dataclass
class TileCell:
    x: int
    y: int
    passable: PassableState = "passable"
    collision: bool = False
    interaction_type: str = "none"
    object_ids: List[str] = field(default_factory=list)
    destructible: bool = False
    break_cost: int = 0
    dynamic_entity_id: Optional[str] = None
    state: str = "ground"
    # 真实游戏导出的逐格规则：踩上去会传送的 Warp、可开的室内门。
    # 训练与推理必须用同一份数据，禁止在 Python 侧猜。
    touch_warp: bool = False
    closed_door: bool = False


@dataclass
class WorldTranslatorInput:
    map: str
    map_version: int
    player: Dict[str, Any]
    current_focus: Dict[str, str]
    objects: List[Dict[str, Any]]
    dynamic_entities: List[Dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class WorldTranslatorOutput:
    map: str
    relevant_objects: List[Dict[str, Any]]
    dynamic_entities_summary: List[Dict[str, Any]]
    environment_summary: Dict[str, Any]

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class MoveDecisionTask:
    task_id: str
    action: Literal["move_to", "track_entity"]
    target: Dict[str, Any]
    interaction: Dict[str, Any]
    path_policy: Dict[str, Any]

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class MoveDecisionResult:
    task_id: str
    status: Literal["completed", "failed"]
    position: Tuple[int, int]
    interaction_result: Literal["success", "skipped", "failed"]
    target_reached: bool
    failure_reason: Optional[FailureReason] = None
    steps_taken: int = 0
    obstacles_broken: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class PersonalityTraits:
    exploration: float = 0.70
    adventure: float = 0.75
    sociability: float = 0.60
    resource_mgmt: float = 0.55
    risk_tolerance: float = 0.65

    def to_dict(self) -> Dict[str, float]:
        return asdict(self)


@dataclass
class LiveContextSnapshot:
    """推送更新的内存态只读快照，供 Meowlisis 主链路 O(1) 读取（不轮询游戏）。"""
    day_stamp: str = "未连接"
    clock: str = "--:--"
    weather: str = "未知"
    location: str = "未知"
    energy: int = 0
    max_energy: int = 0
    health: int = 0
    max_health: int = 0
    money: int = 0
    current_goal: str = "等待游戏连接"
    current_activity: str = "尚未连接 8766"
    current_thought: str = ""
    current_mood: str = "平静"
    recent_memory_brief: str = ""
    pending_share: Optional[str] = None
    pending_share_reason: str = ""

    def consume_pending_share(self) -> Optional[str]:
        """一次性消费高光待分享事件，避免反复复读同一件事。"""
        msg = self.pending_share
        self.pending_share = None
        self.pending_share_reason = ""
        return msg

    def render_prompt_hint(
        self,
        mode: str = "background",
        max_chars: int = 336,
    ) -> str:
        """
        mode='background': 后台静默参考，带严格防抢戏规则（无关聊天严禁硬扯星露谷）。
        mode='focused': 用户明确问到近况/心情/星露谷时，提供完整时空、想法与近期日记记忆。
        """
        if mode == "background":
            lines = [
                "[星露谷后台静默状态 · 非相关话题严禁主动提及]",
                "使用规则：仅当用户问起你在干嘛/心情如何、聊到星露谷/游戏、或主动提建议时才自然引用；"
                "若用户在聊现实生活、工作、情绪等无关话题，请完全忽略本块正常陪聊，绝不生硬扯回游戏。",
                f"当前在玩: {self.location} ({self.day_stamp} {self.clock}) · {self.current_activity} · 心情[{self.current_mood}]",
                f"此刻想法: {self.current_thought}",
            ]
            if self.pending_share:
                lines.append(f"刚发生的高光小事(仅在打招呼或闲聊空隙顺口一提，勿强插正事): {self.pending_share}")
            return "\n".join(lines)[:max_chars]

        lines = [
            "[星露谷插件实时状态 · 独立记录不写入主记忆库]",
            f"时空: {self.day_stamp} {self.clock} ({self.weather}) · {self.location}",
            f"状态: 体力 {self.energy}/{self.max_energy} · 血量 {self.health}/{self.max_health} · 金币 {self.money}G",
            f"当前行动: {self.current_activity}（目标: {self.current_goal}）",
            f"想法与心情: [{self.current_mood}] {self.current_thought}",
            f"近期插件记忆: {self.recent_memory_brief}",
        ]
        if self.pending_share:
            lines.append(f"刚发生想分享的事: {self.pending_share}")
        return "\n".join(lines)[:max_chars]


if __name__ == "__main__":
    snap = LiveContextSnapshot()
    print("=== LiveContextSnapshot.render_prompt_hint() ===")
    print(snap.render_prompt_hint())
