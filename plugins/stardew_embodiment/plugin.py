# -*- coding: utf-8 -*-
"""YGZxingnaoP/.Meowlisis 插件入口：plugins/stardew_embodiment/plugin.py

边界：
- 游戏状态、动作执行、地图数据全部来自游戏内 StardewEmbodiment Mod（REST 8766）。
- 插件只负责语义编排、WorldTranslator、MoveDecision、独立记忆/日记。
- 未连接游戏时绝不输出伪造进度；游玩状态只从 LiveContextSnapshot 读取。
"""
from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from typing import Any, Dict, List

from func.toolbox.plugins.sdk import CHANNEL_MAIN, CHANNEL_QQ, ToolboxPlugin, TriggerTool

from .agent.agent_controller import StardewAgentController
from .agent.game_bridge import BridgeRunner, SMAPIEventBridge
from .agent.map_manager import EntityManager, MapManager
from .agent.memory_manager import PluginMemoryManager
from .agent.move_decision_service import MoveDecisionService
from .agent.world_translator_service import WorldTranslatorService


GAME_OR_STATUS_KEYWORDS = (
    "星露谷", "游戏", "农场", "种田", "矿洞", "史莱姆", "钓鱼", "村民", "潘妮",
    "在干嘛", "干嘛呢", "忙啥", "忙什么", "最近怎么样", "心情", "日记", "复仇", "鸡舍", "种子",
)
GREETING_KEYWORDS = ("在吗", "早安", "早呀", "晚上好", "哈喽", "回来了", "hi", "hello")


def _classify_chat_relevance(text: str) -> str:
    t = (text or "").strip().lower()
    if any(k in t for k in GAME_OR_STATUS_KEYWORDS):
        return "focused"
    if len(t) <= 12 and any(k in t for k in GREETING_KEYWORDS):
        return "greeting"
    return "unrelated"


class StardewControlTool(TriggerTool):
    name = "stardew_embodiment_control"
    description = (
        "开关星露谷数字人插件、传递游玩建议，或在未游玩时按需回忆星露谷日记与记忆"
        "（正在游玩且用户只问在干嘛/心情时无需调用，直接读后台状态即可）。"
    )
    parameters = {
        "action": {"type": "string", "enum": ["start", "stop", "suggest", "recall"]},
        "suggestion": {"type": "string", "description": "玩家给角色的自然语言建议"},
    }
    required = ["action"]
    channels = (CHANNEL_MAIN, CHANNEL_QQ)

    def handle(self, arguments: Dict[str, Any], ctx: Any) -> str:
        action = str((arguments or {}).get("action") or "suggest")
        suggestion = str((arguments or {}).get("suggestion") or "").strip()
        if action == "start":
            return PLUGIN.start_playing()
        if action == "stop":
            return PLUGIN.stop_playing()
        if action == "recall":
            latest_diary = PLUGIN.memory.diaries[0]["content"] if PLUGIN.memory.diaries else "还没写新日记"
            mems = [m["content"] for m in PLUGIN.memory.active_long_term(limit=3)]
            return f"最新星露谷日记：{latest_diary}\n当前未完结念头：{'；'.join(mems) or '暂无'}"
        if suggestion:
            PLUGIN.push_user_suggestion(suggestion)
            return f"收到啦，我把「{suggestion}」记进当前打算里。"
        return PLUGIN.controller.live_context.render_prompt_hint(mode="focused")

    def handle_qq(self, arguments: Dict[str, Any], qq_context: Dict[str, Any], ctx: Any) -> str:
        return self.handle(arguments, ctx)


class Plugin(ToolboxPlugin):
    id = "stardew_embodiment"
    title = "星露谷数字人 (WorldTranslator + MoveDecision)"
    version = "1.0.0"
    default_enabled = False

    def __init__(self) -> None:
        self.ctx = None
        self.config: Dict[str, Any] = {}
        self.map_mgr = MapManager()
        self.ent_mgr = EntityManager(self.map_mgr)
        self.bridge = SMAPIEventBridge()
        self.runner = BridgeRunner(self.bridge)
        self.wt_service = WorldTranslatorService()
        self.move_service = MoveDecisionService(self.map_mgr, self.ent_mgr)
        self.memory = PluginMemoryManager()
        self.controller = StardewAgentController(
            bridge=self.bridge,
            map_mgr=self.map_mgr,
            ent_mgr=self.ent_mgr,
            wt_service=self.wt_service,
            move_service=self.move_service,
            memory=self.memory,
        )
        self._remember_save = ""
        self._setup_done = False

    def trigger_tools(self) -> List[TriggerTool]:
        return [StardewControlTool()]

    def _render_hint(self, mode: str) -> str:
        if not self.controller.playing:
            return (
                "- 星露谷插件（当前未在玩）：仅在用户要求开始玩星露谷，或主动聊起你之前星露谷经历/日记时，"
                "调用 stardew_embodiment_control(action='start'|'recall')；平时严禁无故提及。"
            )
        if not self.controller.connected:
            return (
                "- 星露谷插件（已开启，但游戏未连接）：只能说明游戏还没连上，"
                "严禁编造任何游戏内进度；等 8766 恢复后再开始行动。"
            )
        return self.controller.live_context.render_prompt_hint(mode=mode)

    def prompt_hint(self) -> str:
        if not self.controller.playing:
            return self._render_hint("background")
        return (
            "- 星露谷插件（后台游玩中）：仅在用户要求暂停或提游玩建议时调用 stardew_embodiment_control；"
            "用户问在干嘛/心情/游戏时参考下方后台状态，聊无关日常话题时请完全忽略下方游戏状态。\n\n"
            + self._render_hint("background")
        )

    def qq_knowledge(self, text: str, qq_context: Dict[str, Any], stage: str = "") -> str:
        relevance = _classify_chat_relevance(text)
        if relevance == "focused":
            if self.controller.playing:
                return self._render_hint("focused")
            return f"[星露谷独立记忆 · 当前未在玩] {self.controller.live_context.recent_memory_brief}"
        if relevance == "greeting" and self.controller.playing and self.controller.live_context.pending_share:
            spark = self.controller.live_context.consume_pending_share()
            return f"[可顺口分享的星露谷小事 · 仅提这一次] {spark}"
        return ""

    def setup(self, ctx: Any) -> None:
        self.ctx = ctx
        self.config = dict(getattr(ctx, "config", None) or {})
        base_url = str(self.config.get("game_rest_url") or "http://127.0.0.1:8766")
        self.bridge.base_url = base_url.rstrip("/")
        self.bridge.poll_interval = float(self.config.get("poll_interval") or 2.0)
        self.controller.llm_chat_fn = self._llm_chat
        self.controller.on_proactive_share = self._proactive_say
        if self.config.get("world_translator_url"):
            self.wt_service.endpoint_url = str(self.config["world_translator_url"])
        if self.config.get("world_translator_model"):
            self.wt_service.model_name = str(self.config["world_translator_model"])
        self.move_service.mode = str(self.config.get("movedecision_mode") or "astar")
        if self.config.get("movedecision_onnx_path"):
            onnx_path = Path(str(self.config["movedecision_onnx_path"]))
            if not onnx_path.is_absolute():
                onnx_path = Path(ctx.plugin_dir()) / onnx_path
            self.move_service._try_load_onnx(str(onnx_path))

        export_root = str(self.config.get("world_data_dir") or "").strip()
        self.map_mgr.export_root = Path(export_root) if export_root else (
            Path(ctx.plugin_dir()) / "datasets" / "real_world"
        )
        self._rebind_memory(ctx)
        self.bridge.on("SaveLoaded", self._on_save_loaded)
        self.runner.start()
        self._setup_done = True
        info = self.bridge.ping()
        ctx.log.info(
            "星露谷数字人已初始化：bridge=%s mod=%s version=%s"
            % (self.bridge.base_url, info.get("mod") or info.get("reason") or "未知", info.get("version") or "")
        )

    def _rebind_memory(self, ctx: Any, save: str = "") -> None:
        try:
            root = Path(ctx.data_dir())
        except Exception:  # noqa: BLE001
            root = Path("character") / "plugin_data" / "stardew_embodiment"
        if save:
            root = root / str(save)
        self.memory.rebind(root)
        self.controller.memory = self.memory

    async def _on_save_loaded(self, event: Dict[str, Any]) -> None:
        save = str(event.get("save") or "").strip()
        if save and save != self._remember_save:
            self._remember_save = save
            self._rebind_memory(self.ctx, save)

    def _llm_chat(self, messages: List[Dict[str, str]]) -> str:
        """同步调用主程序文本模型；返回纯文本，由控制器解析 JSON。"""
        if self.ctx is None:
            return ""
        try:
            llm = self.ctx.llm()
            if llm is None or not getattr(llm, "client", None):
                return ""
            response = llm.chat(messages)
            if not response or not getattr(response, "choices", None):
                return ""
            content = getattr(response.choices[0].message, "content", "") or ""
            content = re.sub(r"<think>[\s\S]*?</think>", "", content, flags=re.IGNORECASE)
            return re.sub(r"</?think>", "", content, flags=re.IGNORECASE).strip()
        except Exception as exc:  # noqa: BLE001
            try:
                self.ctx.log.warning("星露谷主 LLM 调用失败：%s" % exc)
            except Exception:  # noqa: BLE001
                pass
            return ""

    def _proactive_say(self, kind: str, message: str) -> None:
        if self.ctx is None:
            return
        fn = getattr(self.ctx, "proactive_say", None)
        if callable(fn):
            try:
                fn(message)
            except Exception:  # noqa: BLE001
                pass

    def start_playing(self) -> str:
        if not self._setup_done:
            return "星露谷插件还没初始化完成。"
        self.controller.playing = True
        save = str(self.config.get("save_name") or "").strip()
        state = self.bridge.ping()
        if not state.get("save") and save:
            try:
                self.bridge.load_save(save)
                return f"好呀，我这就读取存档「{save}」开始玩。"
            except Exception as exc:  # noqa: BLE001
                return f"游戏连上了，但读档失败：{exc}"
        if not self.controller.connected:
            return "好呀，先开着；游戏还没进存档（或 8766 未连接），进档/连上我就开始。"
        self.runner.submit(self.controller.decide_next_semantic_step("start_playing"))
        return "好呀，我接着玩了。"

    def stop_playing(self) -> str:
        self.controller.playing = False
        try:
            self.runner.submit(self.bridge.cancel_async())
        except Exception:  # noqa: BLE001
            pass
        return "行，我先把星露谷放一边休息会儿。"

    def push_user_suggestion(self, text: str) -> None:
        self.memory.add_short_term(f"主人建议：{text}", source="meowlisis_chat")
        try:
            self.runner.submit(self.bridge.push_local_event({"event": "UserIntent", "text": text}))
        except Exception:  # noqa: BLE001
            pass

    def teardown(self) -> None:
        try:
            self.runner.stop()
        except Exception:  # noqa: BLE001
            pass
        self.memory.save()


PLUGIN = Plugin()
