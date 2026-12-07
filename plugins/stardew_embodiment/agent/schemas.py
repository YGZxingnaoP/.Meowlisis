# -*- coding: utf-8 -*-
"""插件运行期共享的轻量数据类（v3）。

只保留主链路/面板真正用到的两个：
- PersonalityTraits：人格参数（插件独立存储，可成长）；
- LiveContextSnapshot：给 Meowlisis 主链路 prompt_hint / qq_knowledge 的 O(1) 只读快照。

旧的 WorldObject/TileCell/WorldTranslatorInput/MoveDecisionTask 等 v1 结构已随
WorldTranslator v1 一起下线，避免“看起来还在用”的死代码误导。
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Dict, Optional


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
    day_stamp: str = ""
    clock: str = ""
    weather: str = ""
    location: str = ""
    energy: int = 0
    max_energy: int = 0
    health: int = 0
    max_health: int = 0
    money: int = 0
    current_goal: str = ""
    current_activity: str = ""
    current_thought: str = ""
    current_mood: str = ""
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
