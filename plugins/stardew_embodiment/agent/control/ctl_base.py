"""控制核基础 mixin：TokenLedger、构造与生命周期、位置/进度辅助、对外快照。"""
from __future__ import annotations

import re
import threading
import time
from typing import Any, Dict, List, Optional

from ..config import StardewConfig
from ..executor_v2 import ExecResult, StardewExecutorV2
from ..game_clock import parse_clock
from ..rest_client import StardewRestClient, StardewRestError
from ..schemas import LiveContextSnapshot
from ..schemas_v2 import MacroPlanResponse, MacroPlanStep, RawAuditLogger
from ..world_data import WorldData
from ..world_translator_v2 import WorldTranslatorV2Service
from .moment_detector import MomentDetector

MINE_INTERIOR_RE = re.compile(r"(?:UndergroundMine|MineShaft)(\d+)", re.IGNORECASE)

COMPLEX_UI_TOOLS = (
    "dialogue", "menu_click", "close_menu", "skip_event", "leave_festival",
    "choose_profession", "set_name", "say", "buy", "sell", "ship_items", "festival", "fight", "eat",
)

UI_TOOL_ALIASES = {
    "advance_dialogue": "dialogue",
    "continue_dialogue": "dialogue",
    "choose_dialogue": "dialogue",
    "dialogue_choice": "dialogue",
    "select_option": "dialogue",
    "choose_option": "dialogue",
    "click": "menu_click",
    "click_button": "menu_click",
    "close": "close_menu",
    "cancel": "close_menu",
    "exit_dialogue": "dialogue",
}

class TokenLedger:
    def __init__(self) -> None:
        self.main_llm_calls = 0
        self.calls_today = 0
        self.day_stamp = ""
        self.prompt_tokens = 0
        self.completion_tokens = 0
        self.wt_calls = 0
        self.local_primitives = 0
        self.candidate_retries = 0

    def start_day(self, day_stamp: str) -> None:
        """按天清零调用计数。

        day_stamp 存在两种写法：快照路径给 "Y1-spring-03"，规划路径给
        "Y1-spring-03 Mon"。统一只取第一段，避免同一天在两种格式间来回切换时
        每次调用都清零（那会让每日 LLM 调用上限彻底失效）。
        """
        parts = str(day_stamp or "").split()
        stamp = parts[0] if parts else ""
        if stamp and stamp != self.day_stamp:
            self.day_stamp = stamp
            self.calls_today = 0

    def record_main_llm(self, prompt_tokens: int, completion_tokens: int) -> None:
        self.main_llm_calls += 1
        self.calls_today += 1
        self.prompt_tokens += int(prompt_tokens)
        self.completion_tokens += int(completion_tokens)

    def summary(self) -> Dict[str, int]:
        return {
            "main_llm_calls": self.main_llm_calls,
            "calls_today": self.calls_today,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "wt_calls": self.wt_calls,
            "local_primitives": self.local_primitives,
            "candidate_retries": self.candidate_retries,
        }

class ControlBaseMixin:
    def __init__(
        self,
        rest: Optional[StardewRestClient] = None,
        world: Optional[WorldData] = None,
        wt_service: Optional[WorldTranslatorV2Service] = None,
        executor: Optional[StardewExecutorV2] = None,
        memory: Any = None,
        llm_chat_fn: Any = None,
        poll_interval: float = 2.0,
        config: Optional[Dict[str, Any]] = None,
    ) -> None:
        self.rest = rest or StardewRestClient()
        self.world = world
        self.wt = wt_service
        self.executor = executor
        self.memory = memory
        self.llm_chat_fn = llm_chat_fn
        self.poll_interval = max(0.5, float(poll_interval))
        self.config = dict(config or {})
        self.cfg = StardewConfig.from_dict(self.config)
        self.max_llm_calls_day = self.cfg.max_llm_calls_per_day
        self.ui_extra_llm_calls = self.cfg.ui_extra_llm_calls
        self.p0_health_ratio = self.cfg.p0_health_ratio
        self.p0_energy_min = self.cfg.p0_energy_min
        self.p0_sleep_clock = self.cfg.p0_sleep_clock

        self.playing = False
        self.live_context = LiveContextSnapshot()
        self.ledger = TokenLedger()
        audit_path = self.cfg.resolve_path(self.cfg.audit_log_path) if self.cfg.audit_log else None
        self.audit = RawAuditLogger(log_path=audit_path)
        self.moments = MomentDetector(
            enabled_events=self.cfg.share.events,
            danger_health_ratio=self.p0_health_ratio,
        )

        self.plan_epoch = 0
        self.macro: Optional[MacroPlanResponse] = None
        self.macro_queue: List[MacroPlanStep] = []
        self.active_step: Optional[MacroPlanStep] = None
        self.last_result: Optional[ExecResult] = None
        self.pending_user_intent: Optional[str] = None
        self._sticky_user_goal = ""
        self._sticky_user_ts = 0.0
        self.interrupted_task: Optional[Dict[str, Any]] = None
        self.active_ui_state: Optional[Dict[str, Any]] = None
        self._dialogue_transcript: List[str] = []
        self._last_dialogue: str = ""
        self.on_proactive_share: Any = None
        self.on_moment_candidate: Any = None

        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._lock = threading.RLock()
        self._last_share_ts = 0.0
        self._last_share_kind = ""
        self._day_stamp = ""
        self._recent_events: List[Dict[str, Any]] = []
        self._seen_event_keys: set = set()
        self.task: Any = None
        self._last_task_brief: Dict[str, Any] = {}
        self._task_review_pending = False
        self._task_stall = 0
        self._tick_count = 0
        self.last_error = ""
        self._recent_errors: List[str] = []
        self._error_streak = 0
        self._p0_deferred = False
        self._pending_diary_days: List[str] = []
        self._failed_diary_days: List[str] = []
        self._p0_reason = ""
        self._p0_ts = 0.0
        self._p0_action = ""
        self._current_step_intent = ""
        self._ui_signature = ""
        self._ui_ts = 0.0
        self._ui_seq_done = 0
        self._ui_last_text = ""
        self._ui_wait_count = 0
        self._ui_replan_reason = ""
        self._last_ui: Dict[str, Any] = {}
        self._last_ui_actions: List[Dict[str, Any]] = []
        self._escalate_until = 0.0
        self._last_escalation = ""
        self._live_refresh_ts = 0.0

    def start_playing(self, save: Optional[str] = None) -> Dict[str, Any]:
        info: Dict[str, Any] = {"ok": False}
        try:
            if save:
                self.rest.load(save)
            state = self.rest.state()
            info = {"ok": bool(state.get("ready")), "save": state.get("save")}
        except StardewRestError as exc:
            return {"ok": False, "reason": str(exc)}
        if not info["ok"]:
            return {"ok": False, "reason": "游戏状态未 ready（存档未加载完成）", "save": info.get("save")}
        self.playing = True
        self.live_context = LiveContextSnapshot()
        self.live_context.current_activity = "刚进游戏，先看看状态"
        self.live_context.current_goal = ""
        self.live_context.current_thought = ""
        self.live_context.current_mood = ""
        self.live_context.recent_memory_brief = ""
        if self.memory is not None and self.memory.diaries:
            self.live_context.recent_memory_brief = str(self.memory.diaries[0].get("content") or "")[:200]
        self.ensure_thread()
        return info

    def stop_playing(self) -> None:
        self.playing = False
        try:
            self.rest.get("/cancel", timeout=5.0)
        except StardewRestError as exc:
            self.last_error = f"停止游玩时 /cancel 失败：{exc}"

    def ensure_thread(self) -> None:
        with self._lock:
            if self._thread and self._thread.is_alive():
                return
            self._stop.clear()
            self._thread = threading.Thread(target=self._loop, name="stardew-embodiment-v2", daemon=True)
            self._thread.start()

    def stop_thread(self) -> None:
        self._stop.set()
        try:
            self.rest.get("/cancel", timeout=5.0)
        except StardewRestError as exc:
            self.last_error = f"停止线程时 /cancel 失败：{exc}"
        t = self._thread
        if t and t.is_alive():
            t.join(timeout=5.0)
            if t.is_alive():
                raise RuntimeError("控制线程 5s 内未退出：拒绝在旧线程仍在跑时重建运行时")

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                if self.playing:
                    self.tick()
                    self._error_streak = 0
            except Exception as exc:
                self.last_error = f"{type(exc).__name__}: {exc}"
                self._error_streak = int(getattr(self, "_error_streak", 0)) + 1
                self._recent_errors.append(self.last_error)
                del self._recent_errors[:-10]
                if self._error_streak >= 3:
                    self.active_step = None
                    self.macro_queue.clear()
                    self._error_streak = 0
            interval = 0.5 if self.task is not None else max(1.0, self.poll_interval)
            self._stop.wait(interval)

    def _pos_str(self) -> str:
        try:
            p = (self.rest.state().get("meta") or {}).get("player") or {}
        except Exception as exc:
            self.last_error = f"读取位置失败：{type(exc).__name__}: {exc}"
            return "(位置未知)"
        if not p:
            return "(位置未知)"
        return f"{(p.get('location') or '?')}({p.get('tile_x')},{p.get('tile_y')})"

    def _can_main_llm(self) -> bool:
        if self.llm_chat_fn is None:
            return False
        return self.ledger.calls_today < self.max_llm_calls_day

    def _can_ui_llm(self) -> bool:
        if self.llm_chat_fn is None:
            return False
        return self.ledger.calls_today < self.max_llm_calls_day + self.ui_extra_llm_calls

    def _current_clock_int(self) -> int:
        """读不到游戏刻时抛错：用默认 06:00 去估算时间窗会直接导致通宵晕倒。"""
        time_raw = (self.rest.state().get("meta", {}).get("game") or {}).get("time")
        if time_raw is None:
            raise RuntimeError("游戏状态缺少 game.time，无法判断时间")
        return parse_clock(time_raw)

    def push_user_suggestion(self, text: str) -> None:
        text = str(text or "").strip()
        self.pending_user_intent = text
        if text:
            self._sticky_user_goal = text
            self._sticky_user_ts = time.time()
        self._idle_until = 0.0
        self._cancel_task()

    def _matches_sticky_goal(self, text: str) -> bool:
        sticky = str(getattr(self, "_sticky_user_goal", "") or "")
        text = str(text or "")
        if not sticky or not text:
            return False
        for kw in ("潘妮", "Penny", "杂货店", "种子", "农场", "钓", "矿洞", "睡", "回家", "鸡", "牛"):
            if kw in sticky and kw in text:
                return True
        return sticky[:4] in text

    def _clear_sticky_if_done(self, text: str) -> None:
        if self._matches_sticky_goal(text):
            self._sticky_user_goal = ""
            self._sticky_user_ts = 0.0

    def _set_progress(self, text: str) -> None:
        self.live_context.current_activity = str(text)[:120]

    def plan_summary(self) -> str:
        if not self.macro and not self.macro_queue and not self.active_step:
            return ""
        parts = []
        if self.active_step:
            parts.append(f"正在做：{self.active_step.intent_text}")
        if self.macro_queue:
            parts.append("接下来：" + "；".join(s.intent_text for s in self.macro_queue[:3]))
        return " / ".join(parts)

    def snapshot(self) -> Dict[str, Any]:
        return {
            "playing": self.playing,
            "epoch": self.plan_epoch,
            "queue": [s.to_dict() for s in self.macro_queue],
            "active": self.active_step.to_dict() if self.active_step else None,
            "last_result": self.last_result.to_dict() if self.last_result else None,
            "task": self._task_brief(),
            "ledger": self.ledger.summary(),
            "live": {
                "clock": self.live_context.clock,
                "location": self.live_context.location,
                "activity": self.live_context.current_activity,
                "goal": self.live_context.current_goal,
                "thought": self.live_context.current_thought,
                "mood": self.live_context.current_mood,
            },
            "last_wt": getattr(self, "_last_wt", {}) or {},
            "last_error": self.last_error,
        }