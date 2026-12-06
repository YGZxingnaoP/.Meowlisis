# -*- coding: utf-8 -*-
"""
双层 Planner 与 Token 账本（Dual-Tier Planner v2）
- Layer 1（主 LLM）：一次下发 2–5 步 MacroPlanStep，遇到复杂交互界面或候选全部耗尽时才被唤醒；
- Layer 2（本地 WT v2）：逐条把小计划接地为跨图目的地 / 候选巡检表 / 简单原语，小异常本地重试（0 主 LLM Token）；
- TokenLedger：真实统计每次主 LLM 调用次数与 Token 消耗，对照旧版 52 工具模式（5,178 tok/次）。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from .schemas_v2 import (
    COMPLEX_UI_TYPES,
    MacroPlanResponse,
    MacroPlanStep,
    SearchCandidate,
    WTOutputV2,
)

OLD_52_TOOL_SCHEMA_TOKENS = 5178
NEW_V2_SCHEMA_TOKENS = 126


@dataclass
class TokenLedger:
    main_llm_calls: int = 0
    main_prompt_tokens: int = 0
    main_completion_tokens: int = 0
    local_wt_calls: int = 0
    local_primitive_executions: int = 0
    local_candidate_retries: int = 0
    complex_ui_escalations: int = 0

    def record_main_llm(self, prompt_tokens: int, completion_tokens: int, is_complex_ui: bool = False) -> None:
        self.main_llm_calls += 1
        self.main_prompt_tokens += prompt_tokens
        self.main_completion_tokens += completion_tokens
        if is_complex_ui:
            self.complex_ui_escalations += 1

    def record_local_wt(self) -> None:
        self.local_wt_calls += 1

    def record_local_primitive(self) -> None:
        self.local_primitive_executions += 1

    def record_candidate_retry(self) -> None:
        self.local_candidate_retries += 1

    def summary(self) -> Dict[str, Any]:
        total_v2 = self.main_prompt_tokens + self.main_completion_tokens
        # 旧模式每执行 1 个原语动作就要调 1 次带 52 个 tool schema 的主 LLM
        equiv_actions = max(1, self.local_primitive_executions + self.main_llm_calls)
        old_est_total = equiv_actions * (OLD_52_TOOL_SCHEMA_TOKENS + 420)
        saving_pct = round((1.0 - total_v2 / max(1, old_est_total)) * 100.0, 1)
        return {
            "main_llm_calls": self.main_llm_calls,
            "main_llm_total_tokens": total_v2,
            "local_wt_calls": self.local_wt_calls,
            "local_primitive_executions": self.local_primitive_executions,
            "local_candidate_retries": self.local_candidate_retries,
            "complex_ui_escalations": self.complex_ui_escalations,
            "old_52tool_estimated_tokens": old_est_total,
            "token_saving_pct": saving_pct,
        }


class DualTierPlanner:
    """管理主 LLM 宏计划队列、去向不明候选巡检游标与复杂交互挂起态。"""

    def __init__(self) -> None:
        self.queue: List[MacroPlanStep] = []
        self.active_step: Optional[MacroPlanStep] = None
        self.active_wt: Optional[WTOutputV2] = None
        self.pending_candidates: List[SearchCandidate] = []
        self.pending_complex_ui: Optional[Dict[str, Any]] = None
        self.ledger = TokenLedger()

    def load_macro_plan(self, resp: MacroPlanResponse) -> None:
        self.queue = list(resp.plan_steps)
        self.active_step = None
        self.active_wt = None
        self.pending_candidates = []

    def next_step(self) -> Optional[MacroPlanStep]:
        if self.active_step is not None and self.active_step.status == "active":
            return self.active_step
        while self.queue:
            st = self.queue.pop(0)
            if st.status == "pending":
                st.status = "active"
                self.active_step = st
                return st
        self.active_step = None
        return None

    def bind_grounding(self, wt_out: WTOutputV2) -> None:
        self.active_wt = wt_out
        self.ledger.record_local_wt()
        # 若是去向不明模式，装填剩余候选地点供本地零 Token 依次巡检
        cands = list(wt_out.destination.search_candidates)
        if cands and cands[0].map_name == wt_out.destination.map_name:
            self.pending_candidates = cands[1:]
        else:
            self.pending_candidates = cands

    def on_search_miss(self) -> Optional[SearchCandidate]:
        """当前候选地图未发现目标（如小猫/Penny 不在首站），先本地切换下一候选，不惊动主 LLM。"""
        if self.pending_candidates:
            nxt = self.pending_candidates.pop(0)
            self.ledger.record_candidate_retry()
            return nxt
        return None

    def should_escalate_ui(self, ui_type: str) -> bool:
        return ui_type in COMPLEX_UI_TYPES

    def mark_active_completed(self) -> None:
        if self.active_step is not None:
            self.active_step.status = "completed"
        self.active_step = None
        self.active_wt = None
        self.pending_candidates = []

    def prompt_hint_summary(self) -> str:
        """供 Meowlisis prompt_hint() O(1) 读取的计划队列紧凑摘要。"""
        parts: List[str] = []
        if self.active_step:
            parts.append(f"执行中: {self.active_step.intent_text}")
        if self.pending_candidates:
            cand_names = "→".join(c.map_name for c in self.pending_candidates[:3])
            parts.append(f"备选巡检: {cand_names}")
        if self.queue:
            queued = " / ".join(s.intent_text for s in self.queue[:3])
            parts.append(f"后续计划: {queued}")
        if self.pending_complex_ui:
            parts.append(f"等待主 LLM 处理复杂界面: {self.pending_complex_ui.get('ui', 'menu')}")
        return " | ".join(parts) if parts else "暂无排队计划"
