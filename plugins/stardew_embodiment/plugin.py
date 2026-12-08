"""星露谷数字人 v2 插件入口（plugins/stardew_embodiment/plugin.py）。"""
from __future__ import annotations

import os
import concurrent.futures
from pathlib import Path
from typing import Any, Dict, List, Optional

MAIN_LLM_TIMEOUT_SEC = 45.0
UI_DECISION_TIMEOUT_SEC = 15.0

try:
    from plugins.base import CHANNEL_MAIN, CHANNEL_QQ, ToolboxPlugin, TriggerTool
except ImportError:
    try:
        from func.toolbox.plugins.sdk import CHANNEL_MAIN, CHANNEL_QQ, ToolboxPlugin, TriggerTool
    except ImportError:
        CHANNEL_MAIN, CHANNEL_QQ = "main", "qq"

        class ToolboxPlugin:
            pass

        class TriggerTool:
            pass

from .agent.agent_controller import StardewAgentController
from .agent.executor_v2 import StardewExecutorV2
from .agent.memory_manager import PluginMemoryManager
from .agent.rest_client import StardewRestClient, StardewRestError
from .agent.world_data import WorldData, get_world_data
from .agent.world_translator_v2 import GroundedWorldIndex, WorldTranslatorV2Service

GAME_OR_STATUS_KEYWORDS = (
    "星露谷", "游戏", "农场", "种田", "矿洞", "史莱姆", "钓鱼", "村民", "潘妮", "小猫", "味噌",
    "在干嘛", "干嘛呢", "忙啥", "忙什么", "最近怎么样", "心情", "日记", "复仇", "鸡舍", "种子",
    "作物", "浇水", "收获", "下矿", "钓鱼",
)
GREETING_KEYWORDS = ("在吗", "早安", "早呀", "晚上好", "哈喽", "回来了", "hi", "hello")

def _classify_chat_relevance(text: str) -> str:
    """零 Token 成本的本地话题门控：区分明确聊游戏/近况 vs 闲聊打招呼 vs 完全无关话题。"""
    t = (text or "").strip().lower()
    if any(k in t for k in GAME_OR_STATUS_KEYWORDS):
        return "focused"
    if len(t) <= 12 and any(k in t for k in GREETING_KEYWORDS):
        return "greeting"
    return "unrelated"

class StardewControlTool(TriggerTool):
    name = "stardew_embodiment_control"
    description = (
        "开关星露谷数字人、传递游玩建议，或按需回忆星露谷日记与记忆、查看当前宏计划队列。"
        "正在游玩且用户只问在干嘛/心情时无需调用，直接读后台状态即可。"
    )
    parameters = {
        "action": {"type": "string", "enum": ["start", "stop", "suggest", "recall", "status"]},
        "suggestion": {"type": "string", "description": "玩家给角色的自然语言建议"},
    }
    required = ["action"]
    channels = (CHANNEL_MAIN, CHANNEL_QQ)

    def handle(self, arguments: Dict[str, Any], ctx: Any) -> str:
        return self._dispatch(arguments)

    def handle_qq(self, arguments: Dict[str, Any], qq_context: Any, ctx: Any) -> str:
        """QQ 渠道：同样的控制语义，但不把整段后台状态塞进 QQ 回复。"""
        action = str((arguments or {}).get("action") or "status")
        if action == "start":
            info = PLUGIN.start_playing()
            return "好呀，我打开星露谷接着玩了。" if info.get("ok") else "星露谷没连上，等会儿再试。"
        if action == "stop":
            PLUGIN.stop_playing()
            return "行，我先歇会儿。"
        if action == "recall":
            return self._dispatch(arguments)
        if action == "suggest":
            return self._dispatch(arguments)
        return PLUGIN.qq_knowledge("在干嘛", dict(qq_context or {}), stage="plugin") or "现在没在玩星露谷。"

    def _dispatch(self, arguments: Dict[str, Any]) -> str:
        action = str((arguments or {}).get("action") or "suggest")
        suggestion = str((arguments or {}).get("suggestion") or "").strip()
        plugin = PLUGIN
        if action == "start":
            info = plugin.start_playing()
            return "好呀，我这就打开星露谷接着玩。" if info.get("ok") else f"游戏没连上：{info.get('reason', '未知原因')}"
        if action == "stop":
            plugin.stop_playing()
            return "行，我先把星露谷放一边休息会儿。"
        if action == "recall":
            latest = plugin.memory.diaries[0]["content"] if plugin.memory.diaries else "还没写新日记"
            mems = [m["content"] for m in plugin.memory.active_summaries(limit=3)]
            return f"最新星露谷日记：{latest}\n当前重要记忆：{'；'.join(mems) or '暂无'}"
        if action == "status":
            return plugin.controller.live_context.render_prompt_hint(mode="focused") or "现在没有在玩星露谷。"
        if suggestion:
            plugin.push_user_suggestion(suggestion)
            return f"收到啦，我把「{suggestion}」记进当前打算里，忙完手头这步就安排。"
        return plugin.controller.live_context.render_prompt_hint(mode="focused")

class Plugin(ToolboxPlugin):
    id = "stardew_embodiment"
    title = "星露谷数字人 v2 (WT v2 + MD v3)"
    version = "2.0.0"
    default_enabled = False

    def __init__(self) -> None:
        self.ctx = None
        self.config: Dict[str, Any] = {}
        self.memory = PluginMemoryManager()
        self.rest = StardewRestClient()
        self.world: Optional[WorldData] = None
        self.wt_service: Optional[WorldTranslatorV2Service] = None
        self.executor: Optional[StardewExecutorV2] = None
        self.controller = StardewAgentController(memory=self.memory)
        self._started = False

    def trigger_tools(self) -> List[TriggerTool]:
        return [StardewControlTool()]

    def interface_tools(self) -> List[Any]:
        return []

    def setup(self, ctx: Any) -> None:
        """插件装配与自动启动。"""
        self.ctx = ctx
        cfg = dict(getattr(ctx, "config", None) or {})
        self.config = cfg
        self.startup_error = ""
        self._build_runtime(cfg)
        if cfg.get("auto_start"):
            try:
                self.start_playing()
            except Exception as exc:
                self.startup_error = f"auto_start 失败：{type(exc).__name__}: {exc}"

    def _build_runtime(self, cfg: Dict[str, Any]) -> None:
        """重建世界索引、WT、执行器与控制器。"""
        base_url = str(cfg.get("game_rest_url") or "http://127.0.0.1:8766")
        self.rest = StardewRestClient(base_url=base_url)
        data_dir = str(cfg.get("world_data_dir") or "").strip()
        self.world = get_world_data(data_dir or None)
        index = GroundedWorldIndex(self.world)
        self.wt_service = WorldTranslatorV2Service(
            index,
            endpoint_url=str(cfg.get("world_translator_url") or "").strip() or None,
            model_name=str(cfg.get("world_translator_model") or "world-translator-v2"),
        )
        self.executor = StardewExecutorV2(self.rest, self.world)
        onnx_path = str(cfg.get("movedecision_onnx_path") or "").strip()
        if onnx_path:
            candidate = Path(onnx_path)
            if not candidate.is_absolute():
                candidate = Path(__file__).resolve().parent / onnx_path
            if not candidate.is_file():
                raise FileNotFoundError(f"movedecision_onnx_path 指向的模型不存在: {candidate}")
            onnx_path = str(candidate)
        mode = str(cfg.get("movedecision_mode") or "astar").lower()
        if onnx_path and mode != "astar":
            from .agent.move_decision_v3 import MoveDecisionRunnerV3, MoveDecisionV3Service
            move_service = MoveDecisionV3Service(self.world, onnx_path, mode=mode)
            if not move_service.available:
                raise RuntimeError(f"MoveDecision v3 模型加载失败（{onnx_path}）：{move_service.load_error}")
            self.executor.bind_move(MoveDecisionRunnerV3(self.rest, self.world, move_service))
        llm_fn = self._make_llm_fn()
        self.controller = StardewAgentController(
            rest=self.rest,
            world=self.world,
            wt_service=self.wt_service,
            executor=self.executor,
            memory=self.memory,
            llm_chat_fn=llm_fn if cfg.get("llm_decision", True) else None,
            poll_interval=float(cfg.get("poll_interval") or 2.0),
            config={
                "share_cooldown_sec": float(cfg.get("share_cooldown_sec") or 1800),
                "max_llm_calls_per_day": int(cfg.get("max_llm_calls_per_day") or 20),
            },
        )
        self.controller.on_proactive_share = self._on_proactive_share

    def _make_llm_fn(self):
        """封装主 LLM 调用（45s 硬超时 + 空 content 检测）。"""
        ctx = self.ctx
        if ctx is None:
            return None
        if callable(getattr(ctx, "llm_chat", None)):
            raw_chat = ctx.llm_chat
        else:
            llm = ctx.llm()
            chat = getattr(llm, "chat", None)
            if not callable(chat):
                raise RuntimeError("主 LLM 对象没有可调用的 chat()")
            raw_chat = chat

        def _content_of(resp: Any) -> Optional[str]:
            """兼容字符串 / OpenAI ChatCompletion 对象 / dict 三种返回形态。"""
            if resp is None:
                return None
            if isinstance(resp, str):
                return resp
            if isinstance(resp, dict):
                for key in ("content", "text"):
                    if isinstance(resp.get(key), str):
                        return str(resp[key])
                choices = resp.get("choices") or []
                if choices and isinstance(choices[0], dict):
                    msg = choices[0].get("message") or {}
                    if isinstance(msg.get("content"), str):
                        return str(msg["content"])
                return None
            choices = getattr(resp, "choices", None)
            if choices:
                msg = getattr(choices[0], "message", None)
                content = getattr(msg, "content", None) if msg is not None else None
                if isinstance(content, str):
                    return content
            return None

        def _fn(messages):
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(raw_chat, messages)
                try:
                    resp = future.result(timeout=MAIN_LLM_TIMEOUT_SEC)
                except concurrent.futures.TimeoutError as exc:
                    raise TimeoutError(f"主 LLM 调用超过 {MAIN_LLM_TIMEOUT_SEC:.0f}s 硬超时") from exc
            content = _content_of(resp)
            if content is None:
                raise RuntimeError(f"主 LLM 返回无法解析的内容：{type(resp).__name__}")
            if not content.strip():
                finish = getattr(resp, "finish_reason", None)
                raise RuntimeError(f"主 LLM 返回空 content（疑似 reasoning 耗尽，finish_reason={finish!r}）")
            return content

        return _fn

    def _on_proactive_share(self, kind: str, message: str) -> None:
        ctx = self.ctx
        fn = getattr(ctx, "proactive_say", None) if ctx is not None else None
        if callable(fn):
            fn(message)

    def teardown(self) -> None:
        self.controller.stop_thread()
        self.memory.save()
        self._started = False

    def start_playing(self) -> Dict[str, Any]:
        """连接游戏、加载存档并启动控制线程。"""
        if self.wt_service is None or self.executor is None:
            self._build_runtime(self.config)
        try:
            self.rest.ping()
        except StardewRestError as exc:
            return {"ok": False, "reason": str(exc)}
        self.controller.stop_thread()
        self._build_runtime(self.config)
        self.world.update_live(self._fetch_live())
        save = str(self.config.get("save_name") or "").strip()
        state = self.rest.state()
        need_load = not bool(state.get("ready")) or (save and str(state.get("save") or "") != save)
        info = self.controller.start_playing(save=save if need_load else None)
        self._started = bool(info.get("ok"))
        if self._started and self.ctx is not None and hasattr(self.ctx, "state"):
            self.ctx.state().enter()
        return info

    def stop_playing(self) -> None:
        """停止游玩并退出状态。"""
        self.controller.stop_playing()
        if self.ctx is not None and hasattr(self.ctx, "state"):
            self.ctx.state().exit()
        self._started = False

    def _fetch_live(self) -> Dict[str, Any]:
        return self.rest.npcs_and_pets()

    def push_user_suggestion(self, text: str) -> None:
        self.controller.push_user_suggestion(text)

    def prompt_hint(self) -> str:
        """向主链路注入游戏状态提示。"""
        if not self.controller.playing:
            return (
                "- 星露谷插件（当前未在玩）：仅在用户要求开始玩星露谷，或主动聊起你之前星露谷经历/日记时，"
                "调用 stardew_embodiment_control(action='start'|'recall')；平时严禁无故提及。"
            )
        base = (
            "- 星露谷插件（后台游玩中）：仅在用户要求暂停或提游玩建议时调用 stardew_embodiment_control；"
            "用户问在干嘛/心情/游戏时参考下方后台状态，聊无关日常话题时请完全忽略下方游戏状态。"
        )
        hint = self.controller.live_context.render_prompt_hint(mode="background")
        plan = self.controller.plan_summary()
        tail = f"\n· 宏计划队列：{plan}" if plan else ""
        return base + "\n\n" + hint + tail

    def qq_knowledge(self, text: str, qq_context: Dict[str, Any], stage: str = "") -> str:
        """按话题相关性返回星露谷知识片段。"""
        relevance = _classify_chat_relevance(text)
        if relevance == "focused":
            if self.controller.playing:
                hint = self.controller.live_context.render_prompt_hint(mode="focused")
                plan = self.controller.plan_summary()
                return hint + (f"\n· 正在推进：{plan}" if plan else "")
            return f"[星露谷独立记忆 · 当前未在玩] {self.controller.recent_memory_brief}"
        if relevance == "greeting" and self.controller.playing and self.controller.live_context.pending_share:
            spark = self.controller.consume_pending_share()
            return f"[可顺口分享的星露谷小事 · 仅提这一次] {spark}"
        return ""

    def state_decl(self) -> Dict[str, Any]:
        """插件状态声明：只做展示与元信息，不占用框架任何能力位（玩游戏不该静音/停弹幕）。"""
        snap = self.controller.snapshot()
        live = snap.get("live") or {}
        return {
            "title": f"星露谷 · {live.get('location') or '未连接'}",
            "caps": {},
            "meta": {
                "playing": bool(snap.get("playing")),
                "location": live.get("location") or "",
                "activity": live.get("activity") or "",
                "goal": live.get("goal") or "",
                "queue": [s.get("intent_text") for s in snap.get("queue") or []],
                "last_error": snap.get("last_error") or "",
                "startup_error": getattr(self, "startup_error", ""),
            },
        }

PLUGIN = Plugin()
