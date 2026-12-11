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
from .agent.config import StardewConfig
from .agent.executor_v2 import StardewExecutorV2
from .agent.memory_manager import PluginMemoryManager
from .agent.rest_client import StardewRestClient, StardewRestError
from .agent.share_bridge import ShareBridge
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
    title = "星露谷数字人 v3"
    version = "3.1.0"
    default_enabled = False

    def __init__(self) -> None:
        self.ctx = None
        self.config: Dict[str, Any] = {}
        self.cfg = StardewConfig()
        self.memory = PluginMemoryManager()
        self.rest = StardewRestClient()
        self.world: Optional[WorldData] = None
        self.wt_service: Optional[WorldTranslatorV2Service] = None
        self.executor: Optional[StardewExecutorV2] = None
        self.share_bridge: Optional[ShareBridge] = None
        self.controller = StardewAgentController(memory=self.memory)
        self.mp_sync_error = ""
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
        """重建世界索引、WT、执行器、分享桥与控制器。"""
        scfg = StardewConfig.from_dict(cfg)
        self.cfg = scfg
        from .agent.social.mp_sync import configure_mp

        configure_mp(scfg.multiplayer)
        self.rest = StardewRestClient(base_url=scfg.rest_url)
        self.memory.set_save_scope(str(scfg.save_name or ""))
        self.world = get_world_data(scfg.world_data_dir or None)
        index = GroundedWorldIndex(self.world)
        self.wt_service = WorldTranslatorV2Service(
            index,
            endpoint_url=scfg.wt_url or None,
            model_name=scfg.wt_model,
            request_timeout=scfg.wt_timeout_sec,
            constrained_decoding=scfg.wt_constrained_decoding,
            live_meta_fn=lambda: (self.rest.state().get("meta") or {}),
        )
        self.executor = StardewExecutorV2(self.rest, self.world)
        self.startup_error = ""
        if scfg.md_onnx_path:
            candidate = scfg.resolve_path(scfg.md_onnx_path, Path(__file__).resolve().parent)
            if not candidate.is_file():
                # 软降级：缺模型不能阻止插件加载，否则全新部署连配置面板都打不开。
                # v3 执行层已禁用 Mod A* 兜底，所以这里只记录原因，真正开跑时再拦截。
                self.startup_error = f"MoveDecision v3 模型不存在：{candidate}"
            else:
                from .agent.move_decision_v3 import MoveDecisionRunnerV3, MoveDecisionV3Service

                move_service = MoveDecisionV3Service(self.world, str(candidate), mode=scfg.md_mode)
                if not move_service.available:
                    self.startup_error = f"MoveDecision v3 模型加载失败（{candidate}）：{move_service.load_error}"
                else:
                    self.executor.bind_move(MoveDecisionRunnerV3(self.rest, self.world, move_service))
        llm_fn = self._make_llm_fn()
        self.controller = StardewAgentController(
            rest=self.rest,
            world=self.world,
            wt_service=self.wt_service,
            executor=self.executor,
            memory=self.memory,
            llm_chat_fn=llm_fn if scfg.llm_decision else None,
            llm_raw_fn=llm_fn if scfg.llm_decision else None,
            poll_interval=scfg.poll_interval,
            config=cfg,
        )
        self.wt_service.audit = self.controller.audit
        self.share_bridge = ShareBridge(
            config=scfg.share,
            ctx=self.ctx,
            rest=self.rest,
            llm_chat_fn=llm_fn,
            live_context=self.controller.live_context,
            memory=self.memory,
        )
        self.controller.on_moment_candidate = self.share_bridge.handle_moment_async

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
            pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
            try:
                future = pool.submit(raw_chat, messages)
                try:
                    resp = future.result(timeout=MAIN_LLM_TIMEOUT_SEC)
                except concurrent.futures.TimeoutError as exc:
                    raise TimeoutError(f"主 LLM 调用超过 {MAIN_LLM_TIMEOUT_SEC:.0f}s 硬超时") from exc
            finally:
                pool.shutdown(wait=False, cancel_futures=True)
            content = _content_of(resp)
            if content is None:
                raise RuntimeError(f"主 LLM 返回无法解析的内容：{type(resp).__name__}")
            if not content.strip():
                finish = getattr(resp, "finish_reason", None)
                raise RuntimeError(f"主 LLM 返回空 content（疑似 reasoning 耗尽，finish_reason={finish!r}）")
            return content

        return _fn

    def teardown(self) -> None:
        self.controller.stop_thread()
        self.memory.save()
        self._started = False

    def start_playing(self) -> Dict[str, Any]:
        """连接游戏、加载存档并启动控制线程。"""
        if self.wt_service is None or self.executor is None:
            self._build_runtime(self.config)
        blocked = str(getattr(self, "startup_error", "") or "")
        if blocked:
            return {"ok": False, "reason": f"启动被拦截：{blocked}；请先在配置面板修正 model.md_onnx_path 或恢复模型文件"}
        try:
            self.rest.ping()
        except StardewRestError as exc:
            return {"ok": False, "reason": str(exc)}
        self.controller.stop_thread()
        self._build_runtime(self.config)
        self.world.update_live(self._fetch_live())
        self._sync_multiplayer_world()
        save = self.cfg.save_name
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

    def _sync_multiplayer_world(self) -> None:
        """进档/重连后立刻热同步农场与全部小屋网格（单机自动跳过）。"""
        self.mp_sync_error = ""
        try:
            from .agent.social.mp_sync import get_mp_sync

            sync = get_mp_sync()
            meta = self.rest.state().get("meta") or {}
            sync.update(meta)
            if sync.active:
                sync.maybe_sync(self.rest, self.world, self.wt_service, meta, force=True)
                self.mp_sync_error = sync.last_sync_error
        except Exception as exc:  # noqa: BLE001 - 同步失败不能阻止开玩（单机也不该被影响）
            self.mp_sync_error = f"{type(exc).__name__}: {exc}"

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
        mp = snap.get("multiplayer") or {}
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
                "mp_sync_error": getattr(self, "mp_sync_error", ""),
                "multiplayer": {
                    "active": bool(mp.get("active")),
                    "mode": mp.get("mode") or "",
                    "is_host": bool(mp.get("is_host")),
                    "home_map": mp.get("home_map") or "",
                    "players": mp.get("players") or [],
                    "houses": mp.get("houses") or [],
                    "chat": mp.get("chat") or {},
                },
            },
        }

PLUGIN = Plugin()
