"""星露谷数字人 v2 插件入口（plugins/stardew_embodiment/plugin.py）。"""
from __future__ import annotations

import os
import json
import socket
import subprocess
import sys
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
import concurrent.futures
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit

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
        "控制星露谷后台游玩进程（start 开始 / stop 停止 / suggest 传递玩家游玩建议 / recall 回忆日记 / status 查状态）。"
        "重要：星露谷后台线程看不到普通聊天回复，只要用户提出游玩建议、提醒、纠偏或改目标"
        "（如浇水、别犁地、出货、种地、下矿、钓鱼、睡觉、停下），必须调用本工具"
        "（action='suggest' + suggestion，或 action='stop'），只口头答应不会在游戏里生效。"
    )
    parameters = {
        "action": {"type": "string", "enum": ["start", "stop", "suggest", "recall", "status"]},
        "suggestion": {"type": "string", "description": "转述给后台星露谷角色的具体游玩建议或纠偏（action='suggest' 时必填）"},
    }
    required = ["action"]
    channels = (CHANNEL_MAIN, CHANNEL_QQ)

    # 明确说“去玩星露谷”时不再赌主 LLM 会不会调工具，先本地启动；
    # 游玩中收到明确停止或具体游玩建议/纠偏时同样旁路直达控制器（主聊天 LLM 在 merged 非思考模式
    # 下常只口头答应不发 tool_call），仍返回 False 让主链路正常回复，不吞用户消息。
    _START_PHRASES = (
        "去玩会儿星露谷", "去玩星露谷", "玩会儿星露谷", "开始玩星露谷",
        "打开星露谷", "接着玩星露谷", "继续玩星露谷", "去星露谷玩",
    )
    _STOP_PHRASES = (
        "别玩星露谷", "不玩星露谷", "不要玩星露谷", "停止玩星露谷", "关掉星露谷",
        "退出星露谷", "暂停星露谷", "停下星露谷",
    )
    _STRONG_GAME_WORDS = (
        "星露谷", "农场", "种地", "种田", "浇水", "犁地", "耕地", "收获", "收菜",
        "种子", "作物", "防风草", "土豆", "花椰菜", "草莓", "挖矿", "下矿", "矿洞",
        "矿石", "铜矿", "钓鱼", "鱼竿", "出货", "出出货", "发货", "发货箱", "出货箱",
        "箱子", "背包", "砍树", "木材", "杂草", "皮埃尔", "彩蛋节", "花舞节",
        "摸猫", "水壶", "喷壶", "锄头", "斧头", "十字镐", "破产", "毁档", "存档",
    )
    _WEAK_GAME_WORDS = (
        "商店", "睡觉", "回屋", "回家", "宠物", "木头", "石头", "节日", "彩蛋", "钱", "亏",
    )
    _DIRECTIVE_WORDS = (
        "别", "不要", "不许", "求你", "停", "先", "快", "多", "记得", "赶紧",
        "换成", "改", "把", "给", "取", "拿", "存", "卖", "买",
        "去浇", "浇水", "浇地", "浇透", "去种", "种下", "种上", "补种", "种点",
        "去收", "收一下", "收菜", "出货", "出出货", "看看", "去翻", "翻翻", "清",
    )
    _STRONG_IMPERATIVE_WORDS = (
        "别", "不要", "不许", "求你", "停下", "快", "多", "记得", "赶紧",
        "出货", "出出货", "浇水", "看看", "去翻",
    )
    _PRAISE_PHRASES = (
        "真厉害", "好厉害", "这么强", "太强了", "真棒", "太棒了", "小能手", "摸摸头", "不愧是",
    )
    _ADDRESSED_IMPERATIVES = (
        "你别", "别再", "别买", "别卖", "别存", "别挖", "别去", "不要", "不许", "求你",
        "快去", "赶紧", "先去", "多出", "去出货", "去卖", "去买", "去睡", "去箱子",
        "去农场", "换钱", "卖掉", "卖出去",
    )
    _PURE_QUERY_PATTERNS = (
        "你在干嘛", "在干什么", "要去干嘛", "多少钱", "剩多少", "干嘛呢",
        "忙什么", "忙啥", "怎么样", "能从", "怎么还在", "为啥", "为什么",
    )
    _NON_IMPERATIVE_BIE = ("别人", "别的", "特别", "区别", "分别", "告别", "别处", "别样")
    _SELF_NARRATIVE_PREFIXES = ("我先", "我要", "我准备", "我刚", "我去", "今天我", "刚才我")

    @classmethod
    def _is_stop_request(cls, compact: str) -> bool:
        if any(p in compact for p in cls._STOP_PHRASES):
            return True
        has_stop = any(w in compact for w in ("先停下", "停下来", "别玩了", "停止游玩", "暂停游戏"))
        has_ctx = any(w in compact for w in ("星露谷", "毁档", "存档", "游戏"))
        return has_stop and has_ctx

    @classmethod
    def _is_gameplay_suggestion(cls, raw_text: str) -> bool:
        text = str(raw_text or "").strip()
        if not text or len(text) > 160:
            return False
        if PLUGIN.controller._is_praise_or_ack(text):
            return False
        compact = "".join(text.split())
        # 剥离“别人/特别/区别…”避免把非否定词误认成祈使“别”
        clean_for_dir = compact
        for word in cls._NON_IMPERATIVE_BIE:
            clean_for_dir = clean_for_dir.replace(word, "")
        # 长句纯夸奖（如“这么强，喵呜还当上种地小能手了，真厉害，摸摸头”）不含强祈使词时不打断任务
        if (any(p in compact for p in cls._PRAISE_PHRASES)
                and not any(w in clean_for_dir for w in cls._STRONG_IMPERATIVE_WORDS)):
            return False
        has_strong_game = any(w in compact for w in cls._STRONG_GAME_WORDS)
        has_weak_game = any(w in compact for w in cls._WEAK_GAME_WORDS)
        if not (has_strong_game or has_weak_game):
            return False
        # 日常自述（如“我先回家睡觉了”“我刚买了杯奶茶花了不少钱”）不误伤后台游戏
        if (not has_strong_game
                and compact.startswith(cls._SELF_NARRATIVE_PREFIXES)
                and not any(w in compact for w in ("你", "喵呜"))):
            return False
        if not has_strong_game and not any(w in clean_for_dir for w in cls._ADDRESSED_IMPERATIVES):
            return False
        if not any(w in clean_for_dir for w in cls._DIRECTIVE_WORDS):
            return False
        is_query = any(q in compact for q in cls._PURE_QUERY_PATTERNS)
        if is_query and not any(w in clean_for_dir for w in cls._STRONG_IMPERATIVE_WORDS):
            return False
        return True

    def route_text(self, text: str, meowid: str = "", channel: str = CHANNEL_MAIN) -> bool:
        if channel not in self.channels:
            return False
        raw = str(text or "").strip()
        compact = "".join(raw.split())
        if not compact:
            return False
        if PLUGIN.controller.playing:
            if self._is_stop_request(compact):
                try:
                    PLUGIN._runtime_log("route_stop", text=raw[:120])
                    PLUGIN.stop_playing()
                except Exception as exc:  # noqa: BLE001 - 停止失败不能吞消息
                    PLUGIN.startup_error = f"关键词停止异常：{type(exc).__name__}: {exc}"
            return False
        if not any(p in compact for p in self._START_PHRASES):
            return False
        if any(w in compact for w in ("别玩", "不玩", "不用", "先不", "停止")):
            return False
        try:
            info = PLUGIN.start_playing()
            if not info.get("ok"):
                PLUGIN.startup_error = f"关键词启动失败：{info.get('reason', '未知原因')}"
        except Exception as exc:  # noqa: BLE001 - 启动失败不能吞消息
            PLUGIN.startup_error = f"关键词启动异常：{type(exc).__name__}: {exc}"
        return False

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
            if not plugin.controller.playing:
                return "我现在还没打开星露谷，要不要先让我进游戏？"
            if not plugin.controller._can_ui_llm():
                return f"收到「{suggestion}」，但今天星露谷的决策额度已经用完，等游戏跨天后再执行。"
            plugin.push_user_suggestion(suggestion)
            return f"收到啦，我把「{suggestion}」传给游戏里的自己了，马上按这个来。"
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
        self._wt_proc: Optional[subprocess.Popen] = None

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
        # 控制器/联机层的轻量运行日志统一写到 logs/plugin_runtime.log
        self.controller.on_runtime_log = self._runtime_log

    def _runtime_log(self, kind: str, **fields: Any) -> None:
        """轻量运行日志：只记轮次/耗时/错误，不写 prompt 原文。"""
        try:
            path = Path(__file__).resolve().parent / "logs" / "plugin_runtime.log"
            path.parent.mkdir(parents=True, exist_ok=True)
            row = {"ts": round(time.time(), 3), "kind": str(kind)}
            row.update(fields)
            with path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
        except Exception:  # noqa: BLE001 - 日志失败不能影响游玩
            pass

    def _make_llm_fn(self):
        """封装主 LLM 调用（30s 硬超时 + 空 content 检测）。"""
        ctx = self.ctx
        if ctx is None:
            return None
        llm_obj = None
        if callable(getattr(ctx, "llm", None)):
            try:
                llm_obj = ctx.llm()
            except Exception:  # noqa: BLE001
                llm_obj = None
        if llm_obj is not None:
            # 与 dashboard 对齐：低温度、不重试、短超时，避免一次抖动拖死整轮。
            try:
                llm_obj.temperature = 0.4
            except Exception:  # noqa: BLE001
                pass
            client = getattr(llm_obj, "client", None)
            if client is not None:
                for attr, value in (("max_retries", 0), ("timeout", 25.0)):
                    try:
                        setattr(client, attr, value)
                    except Exception:  # noqa: BLE001
                        pass
        if callable(getattr(ctx, "llm_chat", None)):
            raw_chat = ctx.llm_chat
        else:
            llm = llm_obj or ctx.llm()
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

        def _finish_reason_of(resp: Any) -> Any:
            """OpenAI ChatCompletion 的 finish_reason 在 choices[0]，不在顶层。"""
            if resp is None:
                return None
            if isinstance(resp, dict):
                choices = resp.get("choices") or []
                if choices and isinstance(choices[0], dict):
                    return choices[0].get("finish_reason")
                return resp.get("finish_reason")
            choices = getattr(resp, "choices", None)
            if choices:
                return getattr(choices[0], "finish_reason", None)
            return getattr(resp, "finish_reason", None)

        def _purpose_of(messages: Any) -> str:
            """粗分 LLM 用途，避免宏计划/界面/日记/分享在日志里混成一团。"""
            text = ""
            for m in messages or []:
                try:
                    if str(m.get("role")) == "system":
                        text = str(m.get("content") or "")
                        break
                except AttributeError:
                    continue
            if "决策者" in text or "macro_plan" in text:
                return "macro_plan"
            if "界面" in text:
                return "ui_decision"
            if "日记" in text or "睡前" in text:
                return "night_diary"
            if "分享" in text:
                return "share"
            return "other"

        def _fn(messages):
            started = time.time()
            purpose = _purpose_of(messages)
            self._runtime_log("llm_request", n_messages=len(messages or []), purpose=purpose)
            pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
            try:
                future = pool.submit(raw_chat, messages)
                try:
                    resp = future.result(timeout=MAIN_LLM_TIMEOUT_SEC)
                except concurrent.futures.TimeoutError as exc:
                    self._runtime_log("llm_timeout", elapsed=round(time.time() - started, 3),
                                      purpose=purpose, timeout=MAIN_LLM_TIMEOUT_SEC)
                    raise TimeoutError(f"主 LLM 调用超过 {MAIN_LLM_TIMEOUT_SEC:.0f}s 硬超时") from exc
            finally:
                pool.shutdown(wait=False, cancel_futures=True)
            content = _content_of(resp)
            if content is None:
                self._runtime_log("llm_bad_response", elapsed=round(time.time() - started, 3),
                                  purpose=purpose, resp_type=type(resp).__name__)
                raise RuntimeError(f"主 LLM 返回无法解析的内容：{type(resp).__name__}")
            if not content.strip():
                finish = _finish_reason_of(resp)
                self._runtime_log("llm_empty", elapsed=round(time.time() - started, 3),
                                  purpose=purpose, finish=str(finish))
                raise RuntimeError(f"主 LLM 返回空 content（疑似 reasoning 耗尽，finish_reason={finish!r}）")
            self._runtime_log("llm_response", elapsed=round(time.time() - started, 3),
                              purpose=purpose, chars=len(content),
                              finish=str(_finish_reason_of(resp)))
            return content

        return _fn

    def teardown(self) -> None:
        self.controller.stop_thread()
        self.memory.save()
        self._started = False

    def _wt_endpoint(self) -> tuple[str, int]:
        """从 wt_url 取出主机和端口，用于启动前探活。"""
        try:
            u = urlsplit(self.cfg.wt_url or "")
            return (u.hostname or "127.0.0.1", int(u.port or (443 if u.scheme == "https" else 80)))
        except (TypeError, ValueError):
            return ("127.0.0.1", 8089)

    def _wt_reachable(self, timeout: float = 0.8) -> bool:
        host, port = self._wt_endpoint()
        try:
            with socket.create_connection((host, port), timeout=timeout):
                return True
        except OSError:
            return False

    def _wt_ready(self, timeout: float = 1.0) -> bool:
        """端口开着不代表模型加载完；llama-server 加载期间会返回 503。"""
        u = urlsplit(self.cfg.wt_url or "")
        if not u.scheme or not u.netloc:
            return False
        url = f"{u.scheme}://{u.netloc}/health"
        try:
            req = Request(url, headers={"Accept": "application/json"})
            with urlopen(req, timeout=timeout) as resp:
                return int(getattr(resp, "status", 200) or 200) < 500
        except HTTPError as exc:
            if exc.code == 404:
                return self._wt_reachable(timeout=timeout)
            return False
        except (URLError, OSError):
            return False

    def _default_wt_command(self, port: int) -> Optional[List[str]]:
        """默认启动命令：只使用工具目录自带的 llama-server（GGUF + LoRA）。"""
        root = Path(__file__).resolve().parent
        server = root / "tools" / "llama.cpp" / "llama-server.exe"
        gguf_dir = root / "checkpoints" / "Qwen3-1.7B-GGUF"
        lora_dir = root / "checkpoints" / "wt_v31_lora_cloud" / "model"
        ggufs = sorted(gguf_dir.glob("*.gguf")) if gguf_dir.is_dir() else []
        loras = sorted(lora_dir.glob("*.gguf")) if lora_dir.is_dir() else []
        if not ggufs or not loras:
            return None
        # 这台机器上 Python 版 llama_cpp 会 0xc000001d；llama-server 是独立构建，更稳。
        if server.is_file():
            return [
                str(server), "-m", str(ggufs[0]), "--lora", str(loras[0]),
                "--host", "127.0.0.1", "--port", str(port),
                "-ngl", "99", "-c", "4096", "--parallel", "1",
                "--reasoning-budget", "0",
                "--alias", str(self.cfg.wt_model or "world-translator-v3"),
            ]
        return None

    def _ensure_wt_service(self) -> Dict[str, Any]:
        """开始游玩前确保 WT 在本机可达；未启动则拉起一次（可配置自定义命令）。"""
        host, port = self._wt_endpoint()
        if host not in ("127.0.0.1", "localhost", "::1"):
            if self._wt_ready():
                return {"ok": True, "remote": True}
            return {"ok": False, "reason": f"WT 远端地址 {host}:{port} 不可达或模型未就绪"}
        if self._wt_ready():
            return {"ok": True, "already": True}
        if not self.cfg.wt_auto_start:
            return {"ok": False, "reason": f"WT {host}:{port} 未启动，且 model.wt_auto_start=false"}
        command: Any = None
        if str(self.cfg.wt_launch_command or "").strip():
            command = str(self.cfg.wt_launch_command).replace("{python}", sys.executable)
        else:
            command = self._default_wt_command(port)
        if not command:
            return {"ok": False, "reason": "WT 未启动，且找不到 tools/llama.cpp/llama-server.exe 或 GGUF/LoRA 权重；请配置 model.wt_launch_command"}
        root = Path(__file__).resolve().parent
        log_path = root / "logs" / "llama_server.log"
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            log_file = open(log_path, "a", encoding="utf-8", buffering=1)
        except OSError:
            log_path = Path(tempfile.gettempdir()) / "stardew_embodiment_llama_server.log"
            log_file = open(log_path, "a", encoding="utf-8", buffering=1)
        try:
            self._wt_proc = subprocess.Popen(
                command,
                cwd=str(root),
                shell=bool(str(self.cfg.wt_launch_command or "").strip()),
                stdout=log_file,
                stderr=subprocess.STDOUT,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except Exception as exc:  # noqa: BLE001 - 启动失败要原样回报
            return {"ok": False, "reason": f"拉起 WT 失败：{type(exc).__name__}: {exc}"}
        deadline = time.time() + float(self.cfg.wt_start_timeout_sec or 120.0)
        while time.time() < deadline:
            if self._wt_ready(timeout=1.0):
                return {"ok": True, "started": True, "pid": self._wt_proc.pid}
            if self._wt_proc.poll() is not None:
                tail = ""
                try:
                    tail = log_path.read_text(encoding="utf-8", errors="replace")[-1200:]
                except OSError:
                    pass
                return {"ok": False, "reason": f"WT 进程提前退出（code={self._wt_proc.returncode}）：{tail}"}
            time.sleep(0.5)
        return {"ok": False, "reason": f"WT 启动超时（{self.cfg.wt_start_timeout_sec:.0f}s），见 logs/llama_server.log"}

    def start_playing(self) -> Dict[str, Any]:
        """连接游戏、加载存档并启动控制线程。"""
        self._runtime_log("start_request")
        if self.wt_service is None or self.executor is None:
            self._build_runtime(self.config)
        blocked = str(getattr(self, "startup_error", "") or "")
        if blocked:
            return {"ok": False, "reason": f"启动被拦截：{blocked}；请先在配置面板修正 model.md_onnx_path 或恢复模型文件"}
        try:
            self.rest.ping()
        except StardewRestError as exc:
            return {"ok": False, "reason": str(exc)}
        wt = self._ensure_wt_service()
        if not wt.get("ok"):
            reason = str(wt.get("reason") or "WT 模型服务未就绪")
            self._runtime_log("start_failed", where="wt", reason=reason[:300])
            return {"ok": False, "reason": reason}
        self._runtime_log("wt_ready", **{k: v for k, v in wt.items() if k in ("already", "started", "pid")})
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
        self._runtime_log("stop_request")
        self.controller.stop_playing()
        if self.ctx is not None and hasattr(self.ctx, "state"):
            self.ctx.state().exit()
        self._started = False

    def _fetch_live(self) -> Dict[str, Any]:
        return self.rest.npcs_and_pets()

    def _sync_multiplayer_world(self) -> None:
        """进档/重连后立刻热同步农场与全部小屋网格（单机自动跳过）。"""
        self.mp_sync_error = ""
        started = time.time()
        try:
            from .agent.social.mp_sync import get_mp_sync

            sync = get_mp_sync()
            meta = self.rest.state().get("meta") or {}
            sync.update(meta)
            if sync.active:
                out = sync.maybe_sync(self.rest, self.world, self.wt_service, meta, force=True)
                self.mp_sync_error = sync.last_sync_error
                self._runtime_log("mp_sync", elapsed=round(time.time() - started, 3),
                                  ok=bool(out.get("ok")), graph=bool(out.get("graph")),
                                  maps=list(out.get("maps") or [])[:8],
                                  errors=list(out.get("errors") or [])[:3], force=True)
        except Exception as exc:  # noqa: BLE001 - 同步失败不能阻止开玩（单机也不该被影响）
            self.mp_sync_error = f"{type(exc).__name__}: {exc}"
            self._runtime_log("mp_sync", elapsed=round(time.time() - started, 3),
                              ok=False, force=True, errors=[self.mp_sync_error[:240]])

    def push_user_suggestion(self, text: str, source: str = "tool") -> None:
        clean = str(text or "").strip()
        if not clean:
            return
        now = time.time()
        last_ts = float(getattr(self, "_last_suggestion_ts", 0.0) or 0.0)
        last_src = str(getattr(self, "_last_suggestion_src", "") or "")
        # route_text 已旁路送达，紧接着主聊天 LLM 若又补调一次 tool，8 秒内去重避免重复打断重规划
        if source == "tool" and last_src == "route_text" and (now - last_ts) < 8.0:
            self._runtime_log("user_suggestion_dedup", text=clean[:120], source=source)
            return
        self._last_suggestion_ts = now
        self._last_suggestion_src = source
        self._runtime_log("user_suggestion", text=clean[:120], source=source,
                          playing=bool(self.controller.playing))
        self.controller.push_user_suggestion(clean)

    def prompt_hint(self) -> str:
        """向主链路注入游戏状态提示。"""
        if not self.controller.playing:
            return (
                "- 星露谷插件（当前未在玩）：仅在用户要求开始玩星露谷，或主动聊起你之前星露谷经历/日记时，"
                "调用 stardew_embodiment_control(action='start'|'recall')；平时严禁无故提及。"
            )
        base = (
            "- 星露谷插件（后台游玩中）：后台游戏线程看不到普通聊天回复。\n"
            "  · 自述、闲聊、提问、语气不明确的内容不要当命令，也不要为了迎合而改计划；正常回复或忽略即可。\n"
            "  · 用户的话大多可能是自己做别的事情的时候来找你聊天，和游戏无关，不用干涉游戏计划。\n"
            "  · 若和游戏有关，用户的话只是参考/建议，不是命令；你自己有主见。只有明确、具体、可执行的游玩建议/纠偏"
            "才调用 stardew_embodiment_control(action='suggest', suggestion='...')；要求停止则 action='stop'。\n"
            "  · 用户仅问在干嘛/心情/近况时直接参考下方状态回答；聊无关日常话题时请忽略下方游戏状态。"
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
