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
from ..social.mp_sync import configure_mp, get_mp_sync
from ..social.mp_director import MpDirector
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
        llm_raw_fn: Any = None,
    ) -> None:
        self.rest = rest or StardewRestClient()
        self.world = world
        self.wt = wt_service
        self.executor = executor
        self.memory = memory
        self.llm_chat_fn = llm_chat_fn
        # 联机聊天快回专用：优先用未包裹的原始 LLM（面板的 chat 包装会记轮次/强解析宏计划）
        self.llm_raw_fn = llm_raw_fn or llm_chat_fn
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
            state_path=(self.memory.root / "moments_state.json") if self.memory is not None else None,
        )
        # 联机社交层：单机存档下 meta.multiplayer 为 null，全部短路
        self.mp = configure_mp(self.cfg.multiplayer)
        self.social = MpDirector(self.cfg.multiplayer, llm_chat_fn=self.llm_raw_fn)
        from ..social.mp_sync import set_abort_check

        set_abort_check(self._mp_abort_reason)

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
        self._current_step_kind = ""
        self._plan_started_ts = 0.0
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
        self._defense_ts = 0.0
        self._defense_fail = 0
        self._event_wait_ts = 0.0
        self._damage_ts = 0.0
        self._events_ts = 0.0
        self._map_refresh_ts = 0.0
        self._budget_sleep_ts = 0.0
        self._budget_waiting_bed = False
        self._map_refresh_ts_by_map: Dict[str, float] = {}
        self._wt_reject_streak: Dict[tuple, int] = {}
        # 同一步最多预跨图 1 次（联机客机 location_hint 与真实小屋地图不同名时防死循环）
        self._travel_tries: Dict[str, int] = {}
        # 连续失败的 target_hint.kind 短期冷却：只作为给主 LLM 的禁用提示，不硬拦
        self._kind_fail_until: Dict[str, float] = {}
        # 插件层运行日志回调：controller 只产生事件，写文件由 plugin._runtime_log 负责
        self.on_runtime_log: Any = None

    def _log_runtime(self, kind: str, **fields: Any) -> None:
        """把计划/拒收/执行/联机同步等事件交给插件日志（未装配时静默跳过）。"""
        fn = getattr(self, "on_runtime_log", None)
        if not callable(fn):
            return
        try:
            fn(kind, **fields)
        except Exception:  # noqa: BLE001 - 日志失败不能影响游玩
            pass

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
            interval = self._tick_interval()
            self._stop.wait(interval)

    def _tick_interval(self) -> float:
        """矿洞里跑 MineTask 时把 tick 压到 80ms（刚受击 20ms），消除动作之间的发呆窗口。"""
        if self.task is None:
            # 有下一步要执行时别固定白等 1 秒；只有真正空队列发呆才用 poll_interval。
            if getattr(self, "active_step", None) is not None or getattr(self, "macro_queue", None):
                return 0.15
            return max(1.0, self.poll_interval)
        loc = str(getattr(self.live_context, "location", "") or "")
        if MINE_INTERIOR_RE.search(loc):
            if time.time() - float(getattr(self, "_damage_ts", 0.0) or 0.0) < 3.0:
                return 0.02
            return 0.08
        return 0.5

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

    _PRAISE_WORDS = (
        "真棒", "太棒", "棒", "厉害", "不错", "好耶", "加油", "牛逼", "牛", "666",
        "可以", "行", "嗯", "谢谢", "辛苦", "干得好", "做得好", "太好了", "可爱", "乖",
        "爱你", "喜欢", "优秀", "漂亮", "好的", "收到", "明白", "ok", "okay", "行吧",
    )
    _ACTION_WORDS = (
        "去", "来", "帮", "砍", "种", "挖", "钓", "买", "卖", "做", "收", "浇", "睡",
        "回", "走", "一起", "别", "停", "等", "找", "给", "拿", "放", "修", "升", "节",
        "矿", "农", "箱子", "木", "石头", "水", "鸡", "牛", "猪", "task", "plan",
    )

    @classmethod
    def _is_praise_or_ack(cls, text: str) -> bool:
        """纯夸奖/应声（真棒、加油、好的、嗯…）不算新指令，不能打断当前计划。"""
        raw = str(text or "").strip().lower()
        if not raw or len(raw) > 12:
            return False
        compact = "".join(ch for ch in raw if ch.isalnum() or "\u4e00" <= ch <= "\u9fff")
        if not compact:
            return False
        if any(w in compact for w in cls._ACTION_WORDS):
            return False
        return any(w in compact for w in cls._PRAISE_WORDS)

    def push_user_suggestion(self, text: str) -> None:
        text = str(text or "").strip()
        if not text:
            return
        # “真棒/加油/好的”只是情绪反馈：保留当前任务继续干，不重新规划、不清计划队列。
        # 否则一次夸奖会触发 40 秒的 LLM 调用并让角色站着不动。
        if self._is_praise_or_ack(text):
            self._last_praise = text
            self.live_context.current_activity = f"收到夸奖（{text[:12]}），继续手头的事"
            if self.active_step is None and self.task is None:
                self._idle_until = 0.0
            return
        self.pending_user_intent = text
        self._sticky_user_goal = text
        self._sticky_user_ts = time.time()
        self._idle_until = 0.0
        self._cancel_task()

    def _matches_sticky_goal(self, text: str) -> bool:
        sticky = str(getattr(self, "_sticky_user_goal", "") or "")
        text = str(text or "")
        if not sticky or not text:
            return False
        # 同义语义组：比如“出出货”与“出货/卖/发货”匹配，做完后及时清掉粘性目标
        groups = (
            ("出货", "出出货", "发货", "卖"),
            ("浇水", "浇灌", "浇地"),
            ("矿洞", "挖矿", "下矿"),
            ("箱子", "宝箱", "存箱", "取货", "取出"),
            ("睡觉", "睡", "回屋", "回家"),
        )
        for grp in groups:
            if any(k in sticky for k in grp) and any(k in text for k in grp):
                return True
        for kw in ("潘妮", "Penny", "杂货店", "种子", "农场", "钓", "鸡", "牛", "砍树", "作物"):
            if kw in sticky and kw in text:
                return True
        return sticky[:4] in text

    def _clear_sticky_if_done(self, text: str) -> None:
        if self._matches_sticky_goal(text):
            self._sticky_user_goal = ""
            self._sticky_user_ts = 0.0

    def _set_progress(self, text: str) -> None:
        self.live_context.current_activity = str(text)[:120]

    # ───────────────────────── 联机 ─────────────────────────

    def _mp_tick(self, meta: Dict[str, Any]) -> None:
        """每 tick：刷新联机状态面、按需热同步农场/多小屋、处理聊天分级。"""
        try:
            self.mp.update(meta)
            if not self.mp.active:
                return
            # 热同步会走 /world/location（主线程 Invoke），有长任务/动作在跑时先跳过，
            # 否则会排在动作后面等到动作结束，把控制循环一起卡住。
            busy = (self.task is not None or self.active_step is not None
                    or bool(getattr(self, "_p0_action", "")))
            if not busy:
                started = time.time()
                sync_out = self.mp.maybe_sync(self.rest, self.world, self.wt, meta)
                if isinstance(sync_out, dict) and not sync_out.get("skipped"):
                    self._log_runtime(
                        "mp_sync",
                        elapsed=round(time.time() - started, 3),
                        ok=bool(sync_out.get("ok")),
                        graph=bool(sync_out.get("graph")),
                        maps=list(sync_out.get("maps") or [])[:8],
                        errors=list(sync_out.get("errors") or [])[:3],
                    )
            self.social.observe(self, meta)
        except Exception as exc:  # noqa: BLE001 - 联机层异常不能打穿控制循环
            self.last_error = f"联机层异常：{type(exc).__name__}: {exc}"

    def _sleep_clock(self) -> int:
        """P0 强睡时间线：联机时提前到 multiplayer.p0_sleep_clock。"""
        base = int(self.p0_sleep_clock)
        if self.mp.active:
            try:
                base = min(base, int(self.mp.settings.p0_sleep_clock))
            except (TypeError, ValueError, AttributeError):
                pass
        return base

    def _mp_abort_reason(self, meta: Dict[str, Any]) -> str:
        """联机长循环（跟随/汇合）的中止条件：停止游玩 / 血线 / 强睡时间。"""
        if not self.playing:
            return "已停止游玩"
        p = (meta or {}).get("player") or {}
        g = (meta or {}).get("game") or {}
        try:
            health = int(p.get("health") or 0)
            max_health = max(1, int(p.get("max_health") or 1))
            clock = int(g.get("time") or 0)
        except (TypeError, ValueError):
            return ""
        if health <= max_health * float(self.p0_health_ratio):
            return "生命告急，先处理保命"
        if clock >= self._sleep_clock():
            return "到强睡时间，先回家睡觉"
        return ""

    def mp_home(self) -> str:
        """联机时自己的小屋，单机回退 FarmHouse。"""
        if self.mp.active and self.mp.home_map:
            return self.mp.home_map
        return "FarmHouse"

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
            "multiplayer": {
                "active": self.mp.active,
                "is_host": self.mp.is_host if self.mp.active else False,
                "mode": self.mp.mode if self.mp.active else "",
                "home_map": self.mp.home_map if self.mp.active else "",
                "players": self.mp.other_players() if self.mp.active else [],
                "me": self.mp.me() if self.mp.active else {},
                "houses": self.mp.houses() if self.mp.active else [],
                "chat": self.mp.chat() if self.mp.active else {},
                "sync_error": self.mp.last_sync_error if self.mp.active else "",
                "social": self.social.snapshot(),
            },
        }