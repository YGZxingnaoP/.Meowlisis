# -*- coding: utf-8 -*-
"""
YGZxingnaoP/.Meowlisis 插件根目录入口：plugins/stardew_embodiment/plugin.py
（注意：Meowlisis 插件加载器直接读取插件根目录下的 plugin.py！）

对接边界：
- 游戏日记、4 类记忆与轨迹完全保存在插件独立目录，不写入主链路记忆库。
- 对话层通过 prompt_hint() / qq_knowledge() O(1) 零轮询注入当前想法、心情与行为。
- 仅在用户明确开关插件或对游戏行程提建议时触发轻量 TriggerTool。
"""
from __future__ import annotations

import asyncio
from typing import Any, Dict, List

try:
    from plugins.base import CHANNEL_MAIN, CHANNEL_QQ, ToolboxPlugin, TriggerTool  # type: ignore
except ImportError:
    CHANNEL_MAIN, CHANNEL_QQ = "main", "qq"
    class ToolboxPlugin:  # 独立运行或单测时的兼容基类
        pass
    class TriggerTool:
        pass

from .agent.agent_controller import StardewAgentController
from .agent.game_bridge import SMAPIEventBridge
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
            PLUGIN.start_playing()
            return "好呀，我打开星露谷接着玩了。"
        if action == "stop":
            PLUGIN.stop_playing()
            return "行，我先把星露谷放一边休息会儿。"
        if action == "recall":
            latest_diary = PLUGIN.memory.diaries[0]["content"] if PLUGIN.memory.diaries else "还没写新日记"
            mems = [m["content"] for m in PLUGIN.memory.active_long_term(limit=3)]
            return f"最新星露谷日记：{latest_diary}\n当前未完结念头：{'；'.join(mems) or '暂无'}"
        if suggestion:
            PLUGIN.push_user_suggestion(suggestion)
            return f"收到啦，我把「{suggestion}」记进当前打算里，忙完手头这步就安排。"
        return PLUGIN.controller.live_context.render_prompt_hint(mode="focused")


class Plugin(ToolboxPlugin):
    id = "stardew_embodiment"
    title = "星露谷数字人 (WorldTranslator + MoveDecision)"
    version = "1.0.0"
    default_enabled = False

    def __init__(self) -> None:
        self.ctx = None
        self.map_mgr = MapManager()
        self.ent_mgr = EntityManager(self.map_mgr)
        self.bridge = SMAPIEventBridge()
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

    def trigger_tools(self) -> List[TriggerTool]:
        return [StardewControlTool()]

    def prompt_hint(self) -> str:
        """
        非侵入式主链路接入：
        - 未在游玩时：只给 1 行休眠能力说明（0 游戏状态噪音），用户问起旧事再按需调用 action='recall'；
        - 正在游玩时：注入带【非相关话题勿主动提及】约束的静默背景块，确保日常聊天绝不被游戏抢戏。
        """
        if not self.controller.playing:
            return (
                "- 星露谷插件（当前未在玩）：仅在用户要求开始玩星露谷，或主动聊起你之前星露谷经历/日记时，"
                "调用 stardew_embodiment_control(action='start'|'recall')；平时严禁无故提及。"
            )
        base = (
            "- 星露谷插件（后台游玩中）：仅在用户要求暂停或提游玩建议时调用 stardew_embodiment_control；"
            "用户问在干嘛/心情/游戏时参考下方后台状态，聊无关日常话题时请完全忽略下方游戏状态。"
        )
        return base + "\n\n" + self.controller.live_context.render_prompt_hint(mode="background")

    def qq_knowledge(self, text: str, qq_context: Dict[str, Any], stage: str = "") -> str:
        """
        QQ 渠道支持按用户消息文本做零成本话题门控：
        - 明确聊近况/心情/星露谷 -> 注入完整 focused 状态；
        - 打招呼且有未消费高光分享 -> 顺口注入 1 行高光并立刻消费清空（绝不复读）；
        - 完全无关话题 -> 返回空字符串（0 Token 噪音、绝不强行抢戏）。
        """
        relevance = _classify_chat_relevance(text)
        if relevance == "focused":
            if self.controller.playing:
                return self.controller.live_context.render_prompt_hint(mode="focused")
            # 没在玩但用户主动问星露谷：给极简最近记忆，不强开游戏
            return f"[星露谷独立记忆 · 当前未在玩] {self.controller.live_context.recent_memory_brief}"
        if relevance == "greeting" and self.controller.playing and self.controller.live_context.pending_share:
            spark = self.controller.live_context.consume_pending_share()
            return f"[可顺口分享的星露谷小事 · 仅提这一次] {spark}"
        return ""

    def setup(self, ctx: Any) -> None:
        self.ctx = ctx
        cfg = getattr(ctx, "config", None) or {}
        if cfg.get("world_translator_url"):
            self.wt_service.endpoint_url = str(cfg["world_translator_url"])
        if cfg.get("movedecision_onnx_path"):
            self.move_service._try_load_onnx(str(cfg["movedecision_onnx_path"]))
        # 若 Meowlisis 提供主动发言回调，则挂载给高光里程碑主动分享门控
        proactive_fn = getattr(ctx, "proactive_say", None)
        if callable(proactive_fn):
            self.controller.on_proactive_share = lambda kind, msg: proactive_fn(msg)
        # 可在此挂载 Meowlisis 内部主 LLM 调用函数到 self.controller.llm_chat_fn

    def teardown(self) -> None:
        self.bridge.stop()
        self.memory.save()

    def start_playing(self) -> None:
        self.controller.playing = True

    def stop_playing(self) -> None:
        self.controller.playing = False

    def push_user_suggestion(self, text: str) -> None:
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(self.bridge.push_local_event({"event": "UserIntent", "text": text}))
        except RuntimeError:
            self.memory.add_short_term(f"主人建议：{text}", source="meowlisis_chat")


PLUGIN = Plugin()
