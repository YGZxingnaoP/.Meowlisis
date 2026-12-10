# -*- coding: utf-8 -*-
"""星露谷数字人 · 本地调试面板（真实运行 + 每轮决策可视化）。

启动：
    D:\\.Meowlisis\\runtime\\311\\python.exe plugins\\stardew_embodiment\\dashboard\\server.py
然后浏览器打开 http://127.0.0.1:8767

设计约束：
- 只读复用 `agent/` 现有逻辑：所有采集都通过「包装实例方法」完成，不改 `agent/` 源文件；
- 只用标准库（http.server / urllib / threading），不引入 fastapi/uvicorn；
- 不伪造数据：面板里的每个事件都来自真实调用（主 LLM 请求/响应、WT 输入/输出、
  执行器进度、controller.ledger），没有事件就显示空状态。

事件（/api/events 与 /api/stream）：
    {seq, ts, kind, payload}
    kind ∈ llm_request | llm_response | plan | exec | wt_input | wt_output |
           ui | ledger | memory | error | status
"""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
import threading
import time
import traceback
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

PLUGIN = Path(__file__).resolve().parents[1]
WORKSPACE = PLUGIN.parents[1]
DASHBOARD_DIR = Path(__file__).resolve().parent
INDEX_FILE = DASHBOARD_DIR / "index.html"
sys.path.insert(0, str(PLUGIN))

from agent.config import load_plugin_config, load_plugin_config_raw

_PLUGIN_CFG = load_plugin_config(PLUGIN)
_PLUGIN_CFG_RAW = load_plugin_config_raw(PLUGIN)

# 两个日志路径都不可写时 main() 不会赋值；模块级先定义，避免 NameError
_LOG_FP: Optional[Any] = None


def _controller_config(save: str) -> Dict[str, Any]:
    """把 config.yml 的完整嵌套配置透传给 controller（它内部会 StardewConfig.from_dict）。"""
    cfg = dict(_PLUGIN_CFG_RAW or {})
    game = dict(cfg.get("game") or {})
    game["save_name"] = str(save or "")
    cfg["game"] = game
    return cfg

SAVE_NAME = _PLUGIN_CFG.save_name or ""
WT_ENDPOINT = _PLUGIN_CFG.wt_url or "http://127.0.0.1:8089/v1/chat/completions"
MODEL_NAME = _PLUGIN_CFG.wt_model or "world-translator-v3"
MD_ONNX = _PLUGIN_CFG.resolve_path(_PLUGIN_CFG.md_onnx_path, PLUGIN)
MD_MODE = _PLUGIN_CFG.md_mode
REST_URL = _PLUGIN_CFG.rest_url

# deepseek-flash 定价（人民币 / 百万 token），来自任务给定口径
PRICE_IN_CNY_PER_M = 1.15
PRICE_OUT_CNY_PER_M = 3.4
WT_INPUT_LIMIT_BYTES = 20 * 1024
MAX_EVENTS = 6000


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------
def now_ts() -> float:
    return round(time.time(), 3)


def hhmmss(ts: Optional[float] = None) -> str:
    return time.strftime("%H:%M:%S", time.localtime(ts if ts is not None else time.time()))


def estimate_tokens(text: str) -> int:
    """和 controller 一致的粗估口径（字符数/2），仅用于请求侧展示，真实 usage 另取。"""
    return max(1, int(len(str(text or "")) / 2))


def cost_cny(prompt_tokens: int, completion_tokens: int) -> float:
    return round(
        (int(prompt_tokens or 0) / 1_000_000.0) * PRICE_IN_CNY_PER_M
        + (int(completion_tokens or 0) / 1_000_000.0) * PRICE_OUT_CNY_PER_M,
        6,
    )


def http_get_json(url: str, timeout: float = 2.0) -> Dict[str, Any]:
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - 只连本机
        body = resp.read().decode("utf-8", errors="replace")
    obj = json.loads(body) if body else {}
    return obj if isinstance(obj, dict) else {"ok": True, "data": obj}


def _truncate_utf8(text: str, limit: int) -> Tuple[str, int]:
    raw = text.encode("utf-8")
    if len(raw) <= limit:
        return text, len(raw)
    head = raw[:limit].decode("utf-8", errors="ignore")
    return head + f"\n…[已截断：原始 {len(raw)} 字节，上限 {limit} 字节]", len(raw)


# ---------------------------------------------------------------------------
# 事件总线（内存环形缓冲 + 条件变量，供 /api/events 与 SSE 使用）
# ---------------------------------------------------------------------------
_EVENT_FP: Any = None
_EVENT_LOCK = threading.Lock()


def _event_log(ev: Dict[str, Any]) -> None:
    """把事件流追加到 events.jsonl；工作区不可写时回落到临时目录。"""
    global _EVENT_FP
    with _EVENT_LOCK:
        if _EVENT_FP is None:
            for cand in (PLUGIN / "logs" / "events.jsonl",
                         Path(tempfile.gettempdir()) / "stardew_dashboard" / "events.jsonl"):
                try:
                    cand.parent.mkdir(parents=True, exist_ok=True)
                    _EVENT_FP = open(cand, "a", encoding="utf-8", buffering=1)  # noqa: SIM115
                    break
                except Exception:  # noqa: BLE001
                    continue
            if _EVENT_FP is None:
                return
        try:
            _EVENT_FP.write(json.dumps(ev, ensure_ascii=False) + "\n")
            _EVENT_FP.flush()
        except Exception:  # noqa: BLE001
            pass


class EventBus:
    def __init__(self, max_events: int = MAX_EVENTS) -> None:
        self._events: List[Dict[str, Any]] = []
        self._max = int(max_events)
        self._seq = 0
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)

    def emit(self, kind: str, payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        with self._cond:
            self._seq += 1
            ev = {
                "seq": self._seq,
                "ts": now_ts(),
                "kind": str(kind),
                "payload": payload if isinstance(payload, dict) else {"value": payload},
            }
            self._events.append(ev)
            if len(self._events) > self._max:
                del self._events[: len(self._events) - self._max]
            self._cond.notify_all()
        _event_log(ev)  # 事件也落盘，便于事后定位卡住/循环
        return ev

    @property
    def last_seq(self) -> int:
        with self._lock:
            return self._seq

    @property
    def count(self) -> int:
        with self._lock:
            return len(self._events)

    def since(self, seq: int) -> Tuple[List[Dict[str, Any]], int]:
        with self._lock:
            seq = max(0, int(seq or 0))
            return [e for e in self._events if e["seq"] > seq], self._seq

    def wait(self, seq: int, timeout: float) -> Tuple[List[Dict[str, Any]], int]:
        deadline = time.time() + max(0.0, float(timeout))
        with self._cond:
            while self._seq <= int(seq or 0):
                remain = deadline - time.time()
                if remain <= 0:
                    return [], self._seq
                self._cond.wait(remain)
            return [e for e in self._events if e["seq"] > int(seq or 0)], self._seq


# ---------------------------------------------------------------------------
# 运行时：装配 controller（同 scripts/play_game.py）、包装采集、会话控制
# ---------------------------------------------------------------------------
class Runtime:
    def __init__(self, bus: EventBus, save: str = SAVE_NAME, wt_url: str = WT_ENDPOINT) -> None:
        self.bus = bus
        self.save = save
        self.wt_url = wt_url
        parts = urllib.parse.urlsplit(wt_url)
        self.wt_health_url = f"{parts.scheme}://{parts.netloc}/health"

        self._lock = threading.RLock()
        self.ctl: Any = None
        self.rest: Any = None
        self.wt: Any = None
        self.executor: Any = None
        self.world: Any = None
        self.llm_name = ""

        self.assemble_status = "idle"  # idle | assembling | ready | error
        self.assemble_error = ""

        self.game: Dict[str, Any] = {"connected": False, "error": "尚未探测", "save": "", "ready": False}
        self.game_state: Dict[str, Any] = {}
        self.wt_status: Dict[str, Any] = {
            "connected": False,
            "url": self.wt_url,
            "adapter": "",
            "error": "尚未探测",
        }

        self.usage: Dict[str, Any] = {
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
            "calls": 0,
            "with_usage": 0,
            "elapsed_sec": 0.0,
        }

        self._round = 0
        self._call_reason = ""
        self._call_intent = ""
        self._llm_called_in_request = False
        self._last_brief: Optional[Dict[str, Any]] = None
        self._last_llm_valid: Optional[bool] = None
        self._last_mem: Optional[Dict[str, Any]] = None
        self._pending_wt_input: Optional[Dict[str, Any]] = None
        self._wt_inflight = 0
        self._default_live = None

        self._session_active = False
        self._session: Dict[str, Any] = {}
        self._session_stop = threading.Event()
        self._stop_monitor = threading.Event()
        self._booted = False

    # ---------------- 启动 ----------------
    def boot(self) -> None:
        if self._booted:
            return
        self._booted = True
        threading.Thread(target=self._assemble, name="stardew-dash-assemble", daemon=True).start()
        threading.Thread(target=self._monitor_loop, name="stardew-dash-monitor", daemon=True).start()

    def _assemble(self) -> None:
        self.assemble_status = "assembling"
        self.bus.emit("status", {"level": "info", "msg": "正在装配 controller（world / WT / 执行器 / MD v3 / 主 LLM）…"})
        try:
            from agent.agent_controller import StardewAgentController
            from agent.executor_v2 import StardewExecutorV2
            from agent.memory_manager import PluginMemoryManager
            from agent.move_decision_v3 import MoveDecisionRunnerV3, MoveDecisionV3Service
            from agent.rest_client import StardewRestClient
            from agent.schemas import LiveContextSnapshot
            from agent.world_data import WorldData
            from agent.world_translator_v2 import GroundedWorldIndex, WorldTranslatorV2Service

            self._default_live = LiveContextSnapshot()

            rest = StardewRestClient(base_url=REST_URL)
            t0 = time.time()
            world = WorldData().load(_PLUGIN_CFG.world_data_dir or None)
            self.bus.emit(
                "status",
                {"level": "info", "msg": f"世界索引已加载（{round(time.time() - t0, 2)}s）"},
            )
            wt = WorldTranslatorV2Service(
                GroundedWorldIndex(world),
                endpoint_url=self.wt_url,
                model_name=MODEL_NAME,
                request_timeout=_PLUGIN_CFG.wt_timeout_sec,
                constrained_decoding=_PLUGIN_CFG.wt_constrained_decoding,
                live_meta_fn=lambda: (rest.state().get("meta") or {}),
            )
            executor = StardewExecutorV2(rest, world)
            md = MoveDecisionV3Service(world, str(MD_ONNX), mode=MD_MODE)
            if md.available:
                executor.bind_move(MoveDecisionRunnerV3(rest, world, md))
                self.bus.emit("status", {"level": "info", "msg": "MoveDecision v3 ONNX 已接入执行器"})
            else:
                self.bus.emit("status", {"level": "warn", "msg": "MoveDecision v3 ONNX 不可用：移动相关步骤会直接转交主 LLM（v3 执行层已禁用 Mod 内部寻路兜底）"})

            chat, llm_name = self._make_chat()
            self.llm_name = llm_name
            ctl = StardewAgentController(
                rest,
                world,
                wt,
                executor,
                memory=PluginMemoryManager(),
                llm_chat_fn=chat,
                llm_raw_fn=getattr(chat, "raw", None),
                poll_interval=0.5,
                config=_controller_config(self.save),
            )
            self._install_hooks(ctl, wt, executor)

            self.rest = rest
            self.world = world
            self.wt = wt
            self.executor = executor
            self.ctl = ctl
            self.assemble_status = "ready"
            self.assemble_error = ""
            self.bus.emit(
                "status",
                {
                    "level": "ok",
                    "msg": f"controller 已就绪（主 LLM = {llm_name or '无（确定性兜底）'}，存档 {self.save}）",
                },
            )
        except Exception as exc:  # noqa: BLE001
            self.assemble_status = "error"
            self.assemble_error = f"{type(exc).__name__}: {exc}"
            self.bus.emit(
                "error",
                {
                    "where": "assemble",
                    "error": self.assemble_error,
                    "traceback": traceback.format_exc()[-4000:],
                },
            )
            self.bus.emit("status", {"level": "error", "msg": f"controller 装配失败：{self.assemble_error}"})

    # ---------------- 主 LLM（装配同 scripts/play_game.py:load_llm，多取真实 usage） ----------------
    def _load_llm_entry(self) -> Optional[Dict[str, Any]]:
        import yaml

        cfg_path = WORKSPACE / "config.yml"
        cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
        llm = cfg.get("llm") or {}
        prefer = "deepseek"
        entry = llm.get(prefer) if isinstance(llm.get(prefer), dict) else None
        if entry is None:
            for name, val in llm.items():
                if isinstance(val, dict) and val.get("api_key") and val.get("base_url") and val.get("model"):
                    entry, prefer = val, name
                    break
        if not entry:
            return None
        api_key = entry.get("api_key")
        base_url = entry.get("base_url")
        model = entry.get("model")
        if not (api_key and base_url and model):
            return None
        return {"name": prefer, "api_key": api_key, "base_url": base_url, "model": model}

    def _make_chat(self) -> Tuple[Optional[Any], str]:
        try:
            entry = self._load_llm_entry()
        except Exception as exc:  # noqa: BLE001
            self.bus.emit("error", {"where": "load_llm", "error": f"读取 config.yml 失败：{exc}"})
            return None, ""
        if not entry:
            self.bus.emit(
                "error",
                {
                    "where": "load_llm",
                    "error": "config.yml 里没有可用的 llm.deepseek（需要 api_key/base_url/model）",
                },
            )
            return None, ""
        try:
            from openai import OpenAI

            client = OpenAI(api_key=entry["api_key"], base_url=entry["base_url"],
                            timeout=25.0, max_retries=0)
        except Exception as exc:  # noqa: BLE001
            self.bus.emit("error", {"where": "load_llm", "error": f"初始化 openai 客户端失败：{exc}"})
            return None, ""
        model = str(entry["model"])
        name = f"{entry['name']}/{model}"

        def chat(messages: List[Dict[str, Any]]) -> str:
            return self._chat(messages, client, model)

        def raw_chat(messages: List[Dict[str, Any]]) -> str:
            # 联机聊天快回：独立用途标记，不占宏规划轮次、不按 MacroPlanResponse 解析
            return self._chat(messages, client, model, purpose="mp_quick_reply")

        chat.raw = raw_chat  # type: ignore[attr-defined]
        return chat, name

    def _chat(self, messages: List[Dict[str, Any]], client: Any, model: str,
              purpose: str = "") -> str:
        msgs = [
            {"role": str(m.get("role") or ""), "content": str(m.get("content") or "")}
            for m in (messages or [])
        ]
        if not purpose:
            # 面板只看 token/原文；日记与 UI 决策不是宏计划，不能按 MacroPlanResponse 判红
            purpose = self._detect_purpose(msgs)
        with self._lock:
            if purpose:
                # 快回/日记/UI 决策不新开轮次，避免打乱正在跑的宏规划轮次
                round_id = self._round
            else:
                self._round += 1
                round_id = self._round
            reason = purpose or self._call_reason or "auto"
            intent = self._call_intent or ""
            self._llm_called_in_request = True
        approx_prompt = sum(estimate_tokens(m["content"]) for m in msgs)
        self.bus.emit(
            "llm_request",
            {
                "round": round_id,
                "model": model,
                "reason": reason,
                "purpose": purpose,
                "user_intent": intent,
                "n_messages": len(msgs),
                "messages": msgs,
                "approx_prompt_tokens": approx_prompt,
                "note": "请求侧 token 为字符数/2 估算；真实 usage 见 llm_response",
            },
        )
        t0 = time.time()
        try:
            try:
                resp = client.chat.completions.create(
                    model=model,
                    messages=msgs,
                    temperature=0.4,
                    max_tokens=2048,
                    timeout=35.0,
                    extra_body={"thinking": {"type": "disabled"}},
                )
            except Exception as first_exc:
                err_s = str(first_exc).lower()
                if any(k in err_s for k in ("thinking", "extra_body", "unknown", "unsupported", "invalid")):
                    resp = client.chat.completions.create(
                        model=model, messages=msgs, temperature=0.4, max_tokens=2048, timeout=35.0
                    )
                else:
                    raise
        except Exception as exc:  # noqa: BLE001
            elapsed = round(time.time() - t0, 3)
            self.bus.emit(
                "error",
                {
                    "where": "main_llm",
                    "round": round_id,
                    "error": f"{type(exc).__name__}: {exc}",
                    "elapsed_sec": elapsed,
                },
            )
            with self._lock:
                self.usage["calls"] += 1
                self.usage["elapsed_sec"] = round(self.usage["elapsed_sec"] + elapsed, 3)
            raise

        content = ""
        finish_reason = ""
        reasoning_chars = 0
        try:
            choice = resp.choices[0]
            content = choice.message.content or ""
            finish_reason = str(getattr(choice, "finish_reason", "") or "")
            rc = getattr(choice.message, "reasoning_content", None)
            if isinstance(rc, str):
                reasoning_chars = len(rc)
        except Exception:  # noqa: BLE001
            content = ""
        usage = self._usage_dict(getattr(resp, "usage", None))
        elapsed = round(time.time() - t0, 3)
        if purpose:
            # 快回输出是 {"reply": "..."}，不属于宏计划契约：不解析、不污染面板的“上次解析”
            parsed, parse_errors = None, []
        else:
            parsed, parse_errors = self._parse_macro(content)
        with self._lock:
            if not purpose:
                self._last_llm_valid = parsed is not None
            self.usage["calls"] += 1
            self.usage["elapsed_sec"] = round(self.usage["elapsed_sec"] + elapsed, 3)
            if usage.get("prompt_tokens") is not None:
                self.usage["with_usage"] += 1
                self.usage["prompt_tokens"] += int(usage["prompt_tokens"] or 0)
                self.usage["completion_tokens"] += int(usage["completion_tokens"] or 0)
                self.usage["total_tokens"] += int(
                    usage.get("total_tokens")
                    or (int(usage.get("prompt_tokens") or 0) + int(usage.get("completion_tokens") or 0))
                )
        self.bus.emit(
            "llm_response",
            {
                "round": round_id,
                "model": model,
                "purpose": purpose,
                "raw": content,
                "parsed": parsed,
                "parse_ok": None if purpose else parsed is not None,
                "parse_errors": parse_errors,
                "finish_reason": finish_reason,
                "reasoning_chars": reasoning_chars,
                "usage": usage,
                "approx_completion_tokens": estimate_tokens(content),
                "elapsed_sec": elapsed,
            },
        )
        return content

    @staticmethod
    def _detect_purpose(msgs: List[Dict[str, Any]]) -> str:
        """从第一条 system 提示词识别“不是宏计划”的调用：界面决策 / 睡前日记。

        只看 system，不扫 user JSON：状态里本来就可能出现 diary/memory 字样，
        扫 user 会把正常宏规划误判成日记。
        """
        system = next((str(m.get("content") or "") for m in msgs
                       if str(m.get("role") or "") == "system"), "")
        if "界面里做操作决策" in system:
            return "ui_decision"
        if "睡前写今天的记录" in system or ('"diary"' in system and "memory" in system):
            return "night_diary"
        return ""

    @staticmethod
    def _usage_dict(usage: Any) -> Dict[str, Optional[int]]:
        def pick(name: str) -> Optional[int]:
            val = getattr(usage, name, None) if usage is not None else None
            try:
                return int(val) if val is not None else None
            except (TypeError, ValueError):
                return None

        return {
            "prompt_tokens": pick("prompt_tokens"),
            "completion_tokens": pick("completion_tokens"),
            "total_tokens": pick("total_tokens"),
        }

    @staticmethod
    def _parse_macro(raw: str) -> Tuple[Optional[Dict[str, Any]], List[str]]:
        """严格解析（与 controller 同一契约，但用独立 audit，不污染 controller 的审计记录）。"""
        try:
            from agent.schemas_v2 import parse_strict_macro_response

            resp, errors = parse_strict_macro_response(str(raw or ""))
            return (resp.to_dict() if resp is not None else None), list(errors)
        except Exception as exc:  # noqa: BLE001
            return None, [f"面板侧解析异常：{type(exc).__name__}: {exc}"]

    def _ledger_payload(self, round_id: int) -> Dict[str, Any]:
        ctl = self.ctl
        ledger = ctl.ledger.summary() if ctl is not None and hasattr(ctl, "ledger") else {}
        with self._lock:
            measured = dict(self.usage)
        measured["cost_cny"] = cost_cny(measured.get("prompt_tokens", 0), measured.get("completion_tokens", 0))
        measured["note"] = "真实 API usage 累计；controller.ledger 为 controller 内部字符数/2 估算"
        return {
            "round": round_id,
            "ledger": ledger,
            "measured": measured,
            "controller_estimated_cost_cny": cost_cny(
                ledger.get("prompt_tokens", 0), ledger.get("completion_tokens", 0)
            ),
            "pricing": {
                "input_cny_per_million": PRICE_IN_CNY_PER_M,
                "output_cny_per_million": PRICE_OUT_CNY_PER_M,
                "model": "deepseek-flash",
            },
        }

    # ---------------- 采集钩子（只包装实例方法，不改源文件） ----------------
    def _install_hooks(self, ctl: Any, wt: Any, executor: Any) -> None:
        rt = self

        # 1) WT 输入：build_input 返回即记录（网络调用之前，面板能立刻看到喂给 WT 的内容）
        orig_build_input = wt.build_input

        def build_input(*args: Any, **kwargs: Any) -> Dict[str, Any]:
            out = orig_build_input(*args, **kwargs)
            step = args[0] if args else kwargs.get("step")
            rt._pending_wt_input = out
            rt.bus.emit("wt_input", rt._wt_input_payload(out, step))
            return out

        wt.build_input = build_input

        # 2) WT 输出：ground_step 结束后记录 output + last_mode + valid + errors + 耗时
        orig_ground = wt.ground_step

        def ground_step(*args: Any, **kwargs: Any) -> Any:
            step = args[0] if args else kwargs.get("step")
            step_dict = step.to_dict(include_runtime=True) if hasattr(step, "to_dict") else None
            with rt._lock:
                rt._wt_inflight += 1
            t0 = time.time()
            try:
                out, report = orig_ground(*args, **kwargs)
            except Exception as exc:  # noqa: BLE001
                rt.bus.emit(
                    "error",
                    {
                        "where": "wt.ground_step",
                        "round": rt._round,
                        "step": step_dict,
                        "error": f"{type(exc).__name__}: {exc}",
                        "traceback": traceback.format_exc()[-4000:],
                    },
                )
                raise
            finally:
                with rt._lock:
                    rt._wt_inflight = max(0, rt._wt_inflight - 1)
            elapsed = time.time() - t0
            rt.bus.emit(
                "wt_output",
                {
                    "round": rt._round,
                    "step": step_dict,
                    "output": out.to_dict() if hasattr(out, "to_dict") else out,
                    "last_mode": str(getattr(wt, "last_mode", "") or ""),
                    "valid": bool(report.valid),
                    "errors": list(getattr(report, "errors", []) or []),
                    "elapsed_sec": round(elapsed, 3),
                },
            )
            rt._pending_wt_input = None
            return out, report

        wt.ground_step = ground_step

        # 3) 执行器：开始 / on_progress 每条 / ExecResult
        orig_execute = executor.execute

        def execute(wt_out: Any, step: Any = None, on_progress: Any = None) -> Any:
            step_dict = step.to_dict(include_runtime=True) if hasattr(step, "to_dict") else None
            step_id = (step_dict or {}).get("step_id", "")

            def progress(text: Any) -> None:
                msg = str(text)
                rt.bus.emit(
                    "exec",
                    {
                        "round": rt._round,
                        "phase": "progress",
                        "step_id": step_id,
                        "text": msg[:500],
                        "ts_text": hhmmss(),
                    },
                )
                if callable(on_progress):
                    try:
                        on_progress(msg)
                    except Exception:  # noqa: BLE001 - 进度回调失败不能影响执行
                        pass

            dest = getattr(wt_out, "destination", None)
            arrival = getattr(wt_out, "arrival_action", None)
            rt.bus.emit(
                "exec",
                {
                    "round": rt._round,
                    "phase": "start",
                    "step": step_dict,
                    "wt_summary": {
                        "mode": str(getattr(wt_out, "destination_resolution_mode", "") or ""),
                        "map": str(getattr(dest, "map_name", "") or ""),
                        "area_type": str(getattr(dest, "area_type", "") or ""),
                        "target_tile": list(getattr(dest, "target_tile", None) or []),
                        "primitive": str(getattr(arrival, "primitive_cmd", "") or ""),
                        "owner": str(getattr(arrival, "execution_owner", "") or ""),
                        "move_strategy": str(getattr(wt_out, "move_strategy", "") or ""),
                    },
                },
            )
            try:
                result = orig_execute(wt_out, step, on_progress=progress)
            except Exception as exc:  # noqa: BLE001
                rt.bus.emit(
                    "error",
                    {
                        "where": "executor.execute",
                        "round": rt._round,
                        "step": step_dict,
                        "error": f"{type(exc).__name__}: {exc}",
                        "traceback": traceback.format_exc()[-4000:],
                    },
                )
                raise
            rt.bus.emit(
                "exec",
                {
                    "round": rt._round,
                    "phase": "result",
                    "step": step_dict,
                    "result": result.to_dict() if hasattr(result, "to_dict") else result,
                },
            )
            return result

        executor.execute = execute

        # 3b) 专项 capability（绕过 executor.execute 时也要发 exec 事件，方便面板看到出货/制作结果）
        orig_gae = ctl._ground_and_execute

        def ground_and_execute(step: Any) -> Any:
            params = getattr(step, "params", None) if step is not None else None
            cap = params.get("capability") if isinstance(params, dict) else None
            if not cap or cap == "facility_batch":
                return orig_gae(step)
            step_dict = step.to_dict(include_runtime=True) if hasattr(step, "to_dict") else None
            rt.bus.emit(
                "exec",
                {
                    "round": rt._round,
                    "phase": "start",
                    "step": step_dict,
                    "wt_summary": {
                        "mode": "capability",
                        "map": "",
                        "area_type": "capability",
                        "target_tile": [],
                        "primitive": str(cap),
                        "owner": "service",
                        "move_strategy": "service",
                    },
                },
            )
            result = orig_gae(step)
            rt.bus.emit(
                "exec",
                {
                    "round": rt._round,
                    "phase": "result",
                    "step": step_dict,
                    "result": result.to_dict() if hasattr(result, "to_dict") else result,
                },
            )
            return result

        ctl._ground_and_execute = ground_and_execute

        # 4) 计划：_apply_macro 之后记录整轮 plan + 队列
        orig_apply = ctl._apply_macro

        def apply_macro(resp: Any) -> None:
            orig_apply(resp)
            rt._emit_plan(resp, source=rt._plan_source())

        ctl._apply_macro = apply_macro

        # 5) P0 保命计划（不走主 LLM，直接排队）：单独记一轮
        orig_p0 = ctl._p0_interrupt

        def p0_interrupt(reason: str) -> None:
            with rt._lock:
                rt._round += 1
                round_id = rt._round
            orig_p0(reason)
            rt.bus.emit(
                "plan",
                {
                    "round": round_id,
                    "source": "p0_interrupt",
                    "reason": str(reason),
                    "mode": getattr(ctl.macro, "mode", "") if ctl.macro else "",
                    "thought": getattr(ctl.macro, "thought", "") if ctl.macro else "",
                    "mood": getattr(ctl.macro, "mood", "") if ctl.macro else "",
                    "complex_action": getattr(ctl.macro, "complex_action", None) if ctl.macro else None,
                    "steps": [s.to_dict(include_runtime=True) for s in (ctl.macro.plan_steps if ctl.macro else [])],
                    "queue": [s.to_dict(include_runtime=True) for s in ctl.macro_queue],
                    "epoch": ctl.plan_epoch,
                },
            )

        ctl._p0_interrupt = p0_interrupt

        # 6) 主 LLM 调用上下文（reason / user_intent）+ UI 事件的 ui_text/ui_options
        orig_request = ctl._request_macro_plan

        def request_macro_plan(user_intent: Optional[str] = None, reason: str = "") -> None:
            with rt._lock:
                rt._call_reason = str(reason or "")
                rt._call_intent = str(user_intent or "")
                rt._llm_called_in_request = False
            if ctl.llm_chat_fn is None:
                # 没有主 LLM 时 controller 走确定性兜底，也给它独立的一轮
                with rt._lock:
                    rt._round += 1
            try:
                orig_request(user_intent=user_intent, reason=reason)
            finally:
                with rt._lock:
                    rt._call_reason = ""
                    rt._call_intent = ""
                    called = rt._llm_called_in_request
                    round_id = rt._round
                # ledger 在 controller 记完账之后发，累计值才和这一轮对得上
                if called:
                    rt.bus.emit("ledger", rt._ledger_payload(round_id))
            if str(reason).startswith("complex_ui"):
                rt._emit_ui(str(reason))

        ctl._request_macro_plan = request_macro_plan

        # 6b) 新界面决策（_decide_ui）→ ui 事件，面板能看到内容与动作
        orig_decide_ui = ctl._decide_ui

        def decide_ui(menu: Dict[str, Any], ui_type: str, last_chance: bool = False) -> Any:
            try:
                actions = orig_decide_ui(menu, ui_type, last_chance=last_chance)
            except Exception as exc:  # noqa: BLE001
                rt.bus.emit("error", {"where": "decide_ui", "error": f"{type(exc).__name__}: {exc}",
                                      "traceback": traceback.format_exc()[-3000:]})
                raise
            rt.bus.emit("ui", {
                "round": rt._round,
                "reason": f"decide_ui:{ui_type}",
                "ui_type": ui_type,
                "ui_text": str(menu.get("text") or ""),
                "ui_options": list(menu.get("options") or []),
                "ui_is_question": bool(menu.get("is_question")),
                "menu": {k: menu.get(k) for k in ("shop", "naming", "letter", "choices", "elements")},
                "actions": actions,
            })
            return actions

        ctl._decide_ui = decide_ui

        # 7) state brief（主 LLM 真看到的 state），UI 事件复用同一份
        orig_brief = ctl._state_brief

        def state_brief() -> Dict[str, Any]:
            brief = orig_brief()
            rt._last_brief = brief
            return brief

        ctl._state_brief = state_brief

        # 8) tick：异常 -> error 事件；成功后同步 live_context（thought/mood/activity）
        orig_tick = ctl.tick

        def tick() -> Dict[str, Any]:
            try:
                out = orig_tick()
            except Exception as exc:  # noqa: BLE001
                rt.bus.emit(
                    "error",
                    {
                        "where": "controller.tick",
                        "round": rt._round,
                        "error": f"{type(exc).__name__}: {exc}",
                        "traceback": traceback.format_exc()[-4000:],
                    },
                )
                raise
            rt._emit_memory()
            try:
                task = ctl._task_brief()
                if task:
                    rt.bus.emit("task", {"round": rt._round, "task": task})
            except Exception:  # noqa: BLE001
                pass
            return out

        ctl.tick = tick

        # 9) 角色主动分享（proactive_say 链路）
        def on_proactive_share(kind: str, message: str) -> None:
            rt.bus.emit(
                "memory",
                {
                    "round": rt._round,
                    "source": "proactive_share",
                    "share_kind": str(kind),
                    "text": str(message),
                },
            )

        def on_moment_candidate(moment: Dict[str, Any]) -> None:
            rt.bus.emit(
                "memory",
                {
                    "round": rt._round,
                    "source": "moment_candidate",
                    "share_kind": str(moment.get("kind") or ""),
                    "text": str(moment.get("fact") or ""),
                },
            )

        ctl.on_moment_candidate = on_moment_candidate
        ctl.on_proactive_share = on_proactive_share

    def _plan_source(self) -> str:
        if self.ctl is not None and self.ctl.llm_chat_fn is None:
            return "local_fallback_no_llm"
        if self._last_llm_valid is True:
            return "main_llm"
        if self._last_llm_valid is False:
            return "fallback_after_invalid_llm"
        return "local_fallback"

    def _emit_plan(self, resp: Any, source: str) -> None:
        ctl = self.ctl
        try:
            self.bus.emit(
                "plan",
                {
                    "round": self._round,
                    "source": source,
                    "mode": str(getattr(resp, "mode", "") or ""),
                    "thought": str(getattr(resp, "thought", "") or ""),
                    "mood": str(getattr(resp, "mood", "") or ""),
                    "complex_action": getattr(resp, "complex_action", None),
                    "steps": [s.to_dict(include_runtime=True) for s in (getattr(resp, "plan_steps", []) or [])],
                    "queue": [s.to_dict(include_runtime=True) for s in (ctl.macro_queue if ctl is not None else [])],
                    "epoch": getattr(ctl, "plan_epoch", 0) if ctl is not None else 0,
                },
            )
        except Exception as exc:  # noqa: BLE001
            self.bus.emit("error", {"where": "emit_plan", "error": f"{type(exc).__name__}: {exc}"})

    def _emit_ui(self, reason: str) -> None:
        brief = self._last_brief or {}
        macro = getattr(self.ctl, "macro", None) if self.ctl is not None else None
        self.bus.emit(
            "ui",
            {
                "round": self._round,
                "reason": reason,
                "ui_type": str(brief.get("active_ui") or ""),
                "ui_text": str(brief.get("ui_text") or ""),
                "ui_options": list(brief.get("ui_options") or []),
                "ui_is_question": bool(brief.get("ui_is_question")),
                "mode": str(getattr(macro, "mode", "") or "") if macro is not None else "",
                "complex_action": getattr(macro, "complex_action", None) if macro is not None else None,
                "thought": str(getattr(macro, "thought", "") or "") if macro is not None else "",
                "mood": str(getattr(macro, "mood", "") or "") if macro is not None else "",
            },
        )

    def _emit_memory(self, force: bool = False) -> None:
        ctl = self.ctl
        if ctl is None:
            return
        live = ctl.live_context
        default = self._default_live
        thought = str(live.current_thought or "")
        mood = str(live.current_mood or "")
        # LiveContextSnapshot 自带占位默认值：没被真实数据/主 LLM 覆盖前不要冒充"角色想法"
        if default is not None and thought == default.current_thought:
            thought = ""
        if default is not None and mood == default.current_mood:
            mood = ""
        snap = {
            "thought": thought,
            "mood": mood,
            "activity": str(live.current_activity or ""),
            "goal": str(live.current_goal or ""),
            "clock": str(live.clock or ""),
            "location": str(live.location or ""),
            "day": str(live.day_stamp or ""),
            "weather": str(live.weather or ""),
            "energy": int(live.energy or 0),
            "max_energy": int(live.max_energy or 0),
            "health": int(live.health or 0),
            "money": int(live.money or 0),
        }
        if not force and snap == self._last_mem:
            return
        if not force and not self.game.get("connected") and snap.get("activity", "").startswith("游戏未连接"):
            # 断连状态只记一次，避免每 tick 刷屏
            if self._last_mem is not None and self._last_mem.get("activity") == snap["activity"]:
                return
        self._last_mem = snap
        payload = {"round": self._round, "source": "live_context"}
        payload.update(snap)
        self.bus.emit("memory", payload)

    # ---------------- WT 输入载荷（20KB 限制） ----------------
    def _wt_input_payload(self, wt_input: Dict[str, Any], step: Any) -> Dict[str, Any]:
        text = json.dumps(wt_input, ensure_ascii=False, default=str)
        head, original = _truncate_utf8(text, WT_INPUT_LIMIT_BYTES)
        truncated = original > WT_INPUT_LIMIT_BYTES
        payload: Dict[str, Any] = {
            "round": self._round,
            "step": step.to_dict(include_runtime=True) if hasattr(step, "to_dict") else None,
            "bytes": original,
            "limit_bytes": WT_INPUT_LIMIT_BYTES,
            "truncated": truncated,
        }
        if truncated:
            payload["data"] = None
            payload["text"] = head
        else:
            payload["data"] = wt_input
        return payload

    # ---------------- 连接状态监视线程 ----------------
    def _monitor_loop(self) -> None:
        while not self._stop_monitor.is_set():
            self._probe_game()
            self._probe_wt()
            self._stop_monitor.wait(3.0)

    def _probe_game(self) -> None:
        rest = self.rest
        if rest is None:
            return
        try:
            state = rest.get("/state", timeout=5.0)
        except Exception as exc:  # noqa: BLE001
            self.game = {"connected": False, "error": str(exc), "save": "", "ready": False}
            return
        if not isinstance(state, dict):
            self.game = {"connected": False, "error": "返回非 JSON 对象", "save": "", "ready": False}
            return
        try:
            self.game_state = self._trim_state(state)
            self.game = {
                "connected": True,
                "error": "",
                "save": str(state.get("save") or ""),
                "ready": bool(state.get("ready")),
            }
        except Exception as exc:  # noqa: BLE001
            self.game = {"connected": False, "error": f"解析 /state 失败：{exc}", "save": "", "ready": False}

    def _probe_wt(self) -> None:
        # WT 正在推理时别用短超时去探活：transformers 后端一次接地 15~45s，
        # /health 会被拖慢，探测超时会把"正在思考"误报成"断连"。
        if self._wt_inflight > 0:
            return
        try:
            body = http_get_json(self.wt_health_url, timeout=2.0)
            ok = bool(body.get("ok")) or str(body.get("status") or "").lower() in ("ok", "ready")
            adapter = str(body.get("adapter") or body.get("model") or "")
            self.wt_status = {"connected": ok, "url": self.wt_url, "adapter": adapter, "error": "" if ok else "health 未就绪"}
        except Exception as exc:  # noqa: BLE001
            self.wt_status = {"connected": False, "url": self.wt_url, "adapter": "", "error": str(exc)}

    @staticmethod
    def _trim_state(state: Dict[str, Any]) -> Dict[str, Any]:
        meta = state.get("meta") or {}
        game = meta.get("game") or {}
        player = meta.get("player") or {}
        menu = meta.get("menu") or {}
        inventory = [
            str(i.get("name") or "")
            for i in (meta.get("inventory") or [])
            if isinstance(i, dict) and i.get("name")
        ]
        clock = int(game.get("time") or 0)
        return {
            "save": str(state.get("save") or ""),
            "ready": bool(state.get("ready")),
            "day": f"Y{game.get('year')}-{game.get('season')}-{game.get('day')}",
            "day_of_week": str(game.get("day_of_week") or ""),
            "clock": f"{clock // 100:02d}:{clock % 100:02d}",
            "raw_clock": clock,
            "weather": "雨天" if game.get("raining") else ("雪天" if game.get("snowing") else "晴天"),
            "festival": game.get("festival"),
            "location": str(player.get("location") or ""),
            "pos": [player.get("tile_x"), player.get("tile_y")],
            "energy": player.get("energy"),
            "max_energy": player.get("max_energy"),
            "health": player.get("health"),
            "max_health": player.get("max_health"),
            "money": player.get("money"),
            "has_rod": player.get("has_rod"),
            "inventory": inventory[:36],
            "used_slots": player.get("used_slots"),
            "free_slots": max(
                0, int(player.get("inventory_slots") or 12) - int(player.get("used_slots") or 0)
            ),
            "menu": {
                "type": str(menu.get("type") or ""),
                "text": str(menu.get("text") or "")[:400],
                "options": list(menu.get("options") or [])[:8],
                "is_question": bool(menu.get("is_question")),
            },
            "npc_count": len(meta.get("npcs") or []),
            "pet_count": len(meta.get("pets") or []),
        }

    # ---------------- 会话控制 ----------------
    def start(self, instruction: str = "", minutes: Any = 3.0) -> Dict[str, Any]:
        instruction = str(instruction or "").strip()
        try:
            minutes_f = float(minutes)
        except (TypeError, ValueError):
            minutes_f = 3.0
        # <=0 表示无限运行（直到手动停止）
        minutes_f = max(0.1, min(600.0, minutes_f)) if minutes_f > 0 else 0.0

        if self.assemble_status != "ready":
            return {
                "ok": False,
                "reason": f"controller 尚未就绪（{self.assemble_status}）"
                + (f"：{self.assemble_error}" if self.assemble_error else ""),
            }
        with self._lock:
            if self._session_active:
                return {"ok": False, "reason": "已经在自动游玩中，先点停止"}
        # 先真实探测游戏：/ping 在标题界面也返回 ok（/state 未读档时会报“还没进存档”），
        # 与 scripts/play_game.py 的探测口径一致。
        try:
            self.rest.ping()
        except Exception as exc:  # noqa: BLE001
            msg = f"游戏未连接（http://127.0.0.1:8766）：{exc}"
            self.bus.emit("error", {"where": "start", "error": msg})
            return {"ok": False, "reason": msg}

        with self._lock:
            if self._session_active:
                return {"ok": False, "reason": "已经在自动游玩中，先点停止"}
            self._session_active = True
            self._session_stop = threading.Event()
            now = time.time()
            self._session = {
                "active": True,
                "instruction": instruction,
                "minutes": minutes_f,
                "started_at": now,
                "deadline": (now + minutes_f * 60.0) if minutes_f > 0 else 0.0,
                "stop_reason": "",
            }
            stop_evt = self._session_stop

        self.bus.emit(
            "status",
            {
                "level": "info",
                "msg": f"收到开始指令：{instruction or '（不指定，由主 LLM 按状态自己决定）'} / {minutes_f} 分钟",
            },
        )
        threading.Thread(
            target=self._run_session,
            args=(instruction, minutes_f, stop_evt),
            name="stardew-dash-session",
            daemon=True,
        ).start()
        return {"ok": True, "instruction": instruction, "minutes": minutes_f}

    def stop(self) -> Dict[str, Any]:
        with self._lock:
            if not self._session_active:
                return {"ok": True, "reason": "当前没有在自动游玩"}
            self._session_stop.set()
            if self._session:
                self._session["stop_reason"] = "manual"
        self.bus.emit("status", {"level": "info", "msg": "收到停止请求"})
        return {"ok": True, "reason": "停止中"}

    def instruct(self, text: str) -> Dict[str, Any]:
        """运行中插话：直接塞进 controller.pending_user_intent，下一 tick 重规划。"""
        text = str(text or "").strip()
        if not text:
            return {"ok": False, "reason": "指令为空"}
        ctl = self.ctl
        if ctl is None:
            return {"ok": False, "reason": "controller 未装配完成"}
        try:
            ctl.push_user_suggestion(text)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "reason": f"{type(exc).__name__}: {exc}"}
        self.bus.emit("status", {"level": "info", "msg": f"运行中指令：{text}"})
        return {"ok": True, "instruction": text}

    def share(self, text: str = "", kind: str = "manual") -> Dict[str, Any]:
        """手动触发一次主动分享；text 为空时用 live_context 里待分享的小事。"""
        ctl = self.ctl
        if ctl is None:
            return {"ok": False, "reason": "controller 未装配完成"}
        text = str(text or "").strip()
        if not text:
            pending = getattr(getattr(ctl, "live_context", None), "pending_share", None)
            text = str(pending or "").strip()
        if not text:
            return {"ok": False, "reason": "没有可分享的内容：输入为空，当前也没有待分享的小事"}
        try:
            # 内部成功后会给 on_proactive_share 回调发 memory 事件，这里不要重复 emit
            ok = bool(ctl.maybe_emit_proactive_share(str(kind or "manual"), text, force=True))
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "reason": f"{type(exc).__name__}: {exc}"}
        if not ok:
            return {"ok": False, "reason": str(getattr(ctl, "last_error", "") or "分享未送出")}
        return {"ok": True, "shared": text}

    def _run_session(self, instruction: str, minutes: float, stop_evt: threading.Event) -> None:
        ctl = self.ctl
        try:
            ping = self.rest.ping()
            current_save = str(ping.get("save") or "")
            # save_name 为空 = 用游戏当前已加载的存档；此时不要强制 /load
            want_save = str(self.save or "").strip()
            if not want_save:
                try:
                    if bool(self.rest.state().get("ready")):
                        self.bus.emit(
                            "status",
                            {"level": "info", "msg": f"沿用游戏当前存档 {current_save or '（未读档）'}，不强制加载"},
                        )
                except Exception:  # noqa: BLE001
                    pass
            elif current_save != want_save:
                self.bus.emit(
                    "status",
                    {"level": "info", "msg": f"加载存档 {want_save}（当前：{current_save or '未读档'}）"},
                )
                self.rest.load(want_save)
                for _ in range(60):
                    if stop_evt.is_set():
                        break
                    try:
                        if self.rest.state().get("ready"):
                            break
                    except Exception:  # noqa: BLE001
                        pass
                    stop_evt.wait(1.0)
            try:
                info = ctl.start_playing(None) if ctl is not None else None
            except Exception as exc:  # noqa: BLE001
                self.bus.emit("error", {"where": "ctl.start_playing", "error": f"{type(exc).__name__}: {exc}"})
                info = None
            if not info or not info.get("ok"):
                reason = (info or {}).get("reason") or "游戏未就绪（/state.ready=false）"
                self.bus.emit("error", {"where": "start_playing", "error": f"无法开始自动游玩：{reason}"})
                return
            self.bus.emit(
                "status",
                {"level": "ok", "msg": f"自动游玩已开始（存档 {self.save}，{('无限运行' if not minutes else str(minutes) + ' 分钟')}，主 LLM {self.llm_name or '无'}）"},
            )
            if instruction:
                ctl.push_user_suggestion(instruction)
                self.bus.emit("status", {"level": "info", "msg": f"已把指令交给主 LLM：{instruction}"})

            deadline = (time.time() + minutes * 60.0) if minutes > 0 else 0.0
            while not stop_evt.is_set():
                if deadline and time.time() >= deadline:
                    break
                stop_evt.wait(1.0)
            if stop_evt.is_set():
                self.bus.emit("status", {"level": "info", "msg": "按停止请求结束自动游玩"})
            else:
                self.bus.emit("status", {"level": "info", "msg": "已到设定时长，结束自动游玩"})
        except Exception as exc:  # noqa: BLE001
            self.bus.emit(
                "error",
                {
                    "where": "session",
                    "error": f"{type(exc).__name__}: {exc}",
                    "traceback": traceback.format_exc()[-4000:],
                },
            )
        finally:
            if ctl is not None:
                try:
                    ctl.stop_playing()
                except Exception:  # noqa: BLE001
                    pass
                try:
                    ctl.stop_thread()
                except Exception:  # noqa: BLE001
                    pass
            with self._lock:
                self._session_active = False
                if self._session:
                    self._session["active"] = False
            self._emit_memory(force=True)
            self.bus.emit("status", {"level": "info", "msg": "自动游玩已停止"})

    def shutdown(self) -> None:
        self._stop_monitor.set()
        with self._lock:
            self._session_stop.set()
        ctl = self.ctl
        if ctl is not None:
            try:
                ctl.stop_playing()
                ctl.stop_thread()
            except Exception:  # noqa: BLE001
                pass

    # ---------------- 快照 ----------------
    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            session = dict(self._session or {})
            usage = dict(self.usage)
        usage["cost_cny"] = cost_cny(usage.get("prompt_tokens", 0), usage.get("completion_tokens", 0))
        usage["pricing"] = {
            "input_cny_per_million": PRICE_IN_CNY_PER_M,
            "output_cny_per_million": PRICE_OUT_CNY_PER_M,
            "model": "deepseek-flash",
        }
        ctl_snapshot: Dict[str, Any] = {}
        if self.ctl is not None:
            try:
                ctl_snapshot = self.ctl.snapshot()
            except Exception as exc:  # noqa: BLE001
                ctl_snapshot = {"error": f"{type(exc).__name__}: {exc}"}
        now = time.time()
        started = session.get("started_at")
        deadline = session.get("deadline")
        wt_state = dict(self.wt_status)
        wt_state["busy"] = self._wt_inflight > 0
        return {
            "ok": True,
            "server_ts": now,
            "assemble": {
                "status": self.assemble_status,
                "error": self.assemble_error,
                "llm": self.llm_name,
                "save": self.save,
                "wt_endpoint": self.wt_url,
                "md_onnx": str(MD_ONNX),
            },
            "session": {
                "active": bool(session.get("active")),
                "instruction": session.get("instruction", ""),
                "minutes": session.get("minutes"),
                "started_at": started,
                "deadline": deadline,
                "elapsed_sec": round(now - started, 1) if started else 0,
                "remaining_sec": round(max(0.0, (deadline or 0) - now), 1) if deadline else 0,
                "stop_reason": session.get("stop_reason", ""),
            },
            "game": dict(self.game),
            "wt": wt_state,
            "game_state": dict(self.game_state),
            "controller": ctl_snapshot,
            "usage": usage,
            "events": {"last_seq": self.bus.last_seq, "count": self.bus.count},
        }


# ---------------------------------------------------------------------------
# HTTP 服务（http.server，无第三方）
# ---------------------------------------------------------------------------
class DashboardServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr: Tuple[str, int], runtime: Runtime) -> None:
        super().__init__(addr, Handler)
        self.runtime = runtime

    def handle_error(self, request: Any, client_address: Any) -> None:
        exc = sys.exc_info()[1]
        if isinstance(exc, (BrokenPipeError, ConnectionResetError, ConnectionAbortedError)):
            return
        super().handle_error(request, client_address)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "StardewDashboard/1.0"

    @property
    def runtime(self) -> Runtime:
        return self.server.runtime  # type: ignore[attr-defined]

    def log_message(self, fmt: str, *args: Any) -> None:
        sys.stderr.write(f"[http] {hhmmss()} {self.address_string()} {fmt % args}\n")

    # ---------- 输出 ----------
    def _send_bytes(self, code: int, body: bytes, content_type: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _send_json(self, code: int, obj: Dict[str, Any]) -> None:
        body = json.dumps(obj, ensure_ascii=False, default=str).encode("utf-8")
        self._send_bytes(code, body, "application/json; charset=utf-8")

    def _serve_index(self) -> None:
        if not INDEX_FILE.is_file():
            self._send_bytes(500, f"index.html 不存在：{INDEX_FILE}".encode("utf-8"), "text/plain; charset=utf-8")
            return
        self._send_bytes(200, INDEX_FILE.read_bytes(), "text/html; charset=utf-8")

    # ---------- GET ----------
    def do_GET(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path.rstrip("/") or "/"
        query = urllib.parse.parse_qs(parsed.query)
        try:
            if path in ("/", "/index.html"):
                self._serve_index()
            elif path == "/api/state":
                self._send_json(200, self.runtime.snapshot())
            elif path == "/api/events":
                since = int((query.get("since") or ["0"])[0] or 0)
                wait_s = float((query.get("wait") or ["0"])[0] or 0)
                if wait_s > 0:
                    events, last = self.runtime.bus.wait(since, min(wait_s, 25.0))
                else:
                    events, last = self.runtime.bus.since(since)
                self._send_json(200, {"ok": True, "events": events, "last_seq": last, "count": len(events)})
            elif path == "/api/stream":
                self._serve_stream(query)
            elif path == "/api/health":
                self._send_json(200, {"ok": True, "ts": now_ts(), "assemble": self.runtime.assemble_status})
            else:
                self._send_json(404, {"ok": False, "reason": f"未知路径：{parsed.path}"})
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception as exc:  # noqa: BLE001
            try:
                self._send_json(500, {"ok": False, "reason": f"{type(exc).__name__}: {exc}"})
            except Exception:  # noqa: BLE001
                pass

    def _serve_stream(self, query: Dict[str, List[str]]) -> None:
        bus = self.runtime.bus
        since_raw = (query.get("since") or ["0"])[0] or "0"
        try:
            last = int(since_raw)
        except ValueError:
            last = 0
        if last <= 0:
            last = bus.last_seq
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.end_headers()
        try:
            self.wfile.write(b"retry: 1500\n\n")
            self.wfile.flush()
            while True:
                events, new_last = bus.wait(last, 15.0)
                if events:
                    for ev in events:
                        chunk = f"id: {ev['seq']}\ndata: {json.dumps(ev, ensure_ascii=False, default=str)}\n\n"
                        self.wfile.write(chunk.encode("utf-8"))
                    last = new_last
                else:
                    self.wfile.write(b": keep-alive\n\n")
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            return

    # ---------- POST ----------
    def do_POST(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path.rstrip("/") or "/"
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length > 0 else b""
        try:
            data = json.loads(raw.decode("utf-8")) if raw else {}
            if not isinstance(data, dict):
                data = {}
        except Exception:  # noqa: BLE001
            data = {}
        try:
            if path == "/api/start":
                res = self.runtime.start(data.get("instruction", ""), data.get("minutes", 3))
            elif path == "/api/instruct":
                res = self.runtime.instruct(data.get("instruction", ""))
            elif path == "/api/share":
                res = self.runtime.share(data.get("text", ""), data.get("kind", "manual"))
            elif path == "/api/stop":
                res = self.runtime.stop()
            else:
                self._send_json(404, {"ok": False, "reason": f"未知路径：{parsed.path}"})
                return
            self._send_json(200, res)
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception as exc:  # noqa: BLE001
            self._send_json(500, {"ok": False, "reason": f"{type(exc).__name__}: {exc}"})


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------
class _Tee:
    """把 stdout/stderr 同时写到控制台和日志文件，避免控制台最小化后什么都留不下。"""
    def __init__(self, *streams: Any) -> None:
        self._streams = streams

    def write(self, data: str) -> int:
        for s in self._streams:
            try:
                s.write(data)
                s.flush()
            except Exception:  # noqa: BLE001 - 日志写失败不能影响主流程
                pass
        return len(data)

    def flush(self) -> None:
        for s in self._streams:
            try:
                s.flush()
            except Exception:  # noqa: BLE001
                pass

    def isatty(self) -> bool:
        return False


def main(argv: Optional[List[str]] = None) -> int:
    try:  # Windows 控制台默认 GBK 时中文可能炸
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001
        pass

    # 日志落盘：优先 plugins/../logs/dashboard.log；工作区不可写时回落到系统临时目录
    global _LOG_FP
    _log_path = None
    for _cand in (PLUGIN / "logs" / "dashboard.log",
                  Path(tempfile.gettempdir()) / "stardew_dashboard" / "dashboard.log"):
        try:
            _cand.parent.mkdir(parents=True, exist_ok=True)
            _LOG_FP = open(_cand, "a", encoding="utf-8", buffering=1)  # noqa: SIM115
            _log_path = _cand
            break
        except Exception:  # noqa: BLE001
            continue
    if _LOG_FP is not None:
        _LOG_FP.write("\n" + "=" * 68 + "\n")
        _LOG_FP.write(f"[dashboard] start {time.strftime('%Y-%m-%d %H:%M:%S')} argv={argv}\n")
        _LOG_FP.write(f"[dashboard] log={_log_path}\n")
        _LOG_FP.flush()
        sys.stdout = _Tee(sys.stdout, _LOG_FP)  # type: ignore[assignment]
        sys.stderr = _Tee(sys.stderr, _LOG_FP)  # type: ignore[assignment]
        print(f"[dashboard] 日志: {_log_path}", flush=True)

    ap = argparse.ArgumentParser(description="星露谷数字人本地调试面板")
    ap.add_argument("--host", default="127.0.0.1", help="监听地址（默认只绑本机）")
    ap.add_argument("--port", type=int, default=8767, help="端口（默认 8767）")
    ap.add_argument("--save", default=SAVE_NAME,
                    help=f"存档名（默认取 config.yml 的 game.save_name；留空=沿用游戏当前存档）。当前={SAVE_NAME or '（空）'}")
    ap.add_argument("--wt-url", default=WT_ENDPOINT, help="WT v2 OpenAI 兼容端点")
    args = ap.parse_args(argv)

    bus = EventBus()
    runtime = Runtime(bus, save=args.save, wt_url=args.wt_url)
    runtime.boot()
    server = DashboardServer((args.host, args.port), runtime)
    print("=" * 68, flush=True)
    print(f"[dashboard] 星露谷数字人调试面板: http://{args.host}:{args.port}/", flush=True)
    print(f"[dashboard] 游戏 REST : http://127.0.0.1:8766", flush=True)
    print(f"[dashboard] WT 服务   : {args.wt_url}", flush=True)
    print(f"[dashboard] 存档      : {args.save}", flush=True)
    print("[dashboard] Ctrl+C 退出", flush=True)
    print("=" * 68, flush=True)
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        print("\n[dashboard] 正在退出…", flush=True)
    finally:
        runtime.shutdown()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
