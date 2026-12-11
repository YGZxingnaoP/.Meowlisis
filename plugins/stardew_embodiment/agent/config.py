from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

PLUGIN_ROOT = Path(__file__).resolve().parents[1]

DEFAULT_SHARE_EVENTS: Dict[str, bool] = {
    "new_friend": True,
    "upgrade": True,
    "defeated": True,
    "narrow_escape": True,
    "milestone": True,
}


def _dict(data: Any, key: str) -> Dict[str, Any]:
    val = (data or {}).get(key) if isinstance(data, dict) else None
    return val if isinstance(val, dict) else {}


def _bool(val: Any, default: bool) -> bool:
    if val is None:
        return default
    if isinstance(val, str):
        return val.strip().lower() not in ("", "0", "false", "no", "off")
    return bool(val)


def _int(val: Any, default: int, low: int, high: int) -> int:
    try:
        out = int(val)
    except (TypeError, ValueError):
        out = default
    return max(low, min(high, out))


def _float(val: Any, default: float, low: float, high: float) -> float:
    try:
        out = float(val)
    except (TypeError, ValueError):
        out = default
    return max(low, min(high, out))


def _str(val: Any, default: str = "") -> str:
    if val is None:
        return default
    return str(val).strip()


def _str_list(val: Any) -> List[str]:
    if val is None:
        return []
    if isinstance(val, str):
        parts = val.replace("，", ",").replace("\n", ",").split(",")
        return [p.strip() for p in parts if p.strip()]
    if isinstance(val, (list, tuple, set)):
        return [str(x).strip() for x in val if str(x).strip()]
    return []


@dataclass
class ShareConfig:
    enabled: bool = True
    cooldown_sec: int = 600
    max_per_day: int = 8
    max_chars: int = 32
    voice_enabled: bool = True
    qq_enabled: bool = False
    qq_groups: List[str] = field(default_factory=list)
    qq_users: List[str] = field(default_factory=list)
    qq_with_screenshot: bool = True
    events: Dict[str, bool] = field(default_factory=lambda: dict(DEFAULT_SHARE_EVENTS))

    def event_enabled(self, kind: str) -> bool:
        return bool(self.events.get(str(kind or ""), True))

    def has_qq_targets(self) -> bool:
        return bool(self.qq_enabled and (self.qq_groups or self.qq_users))

    def available_channels(self) -> List[str]:
        ch: List[str] = []
        if self.voice_enabled:
            ch.append("voice")
        if self.has_qq_targets():
            ch.append("qq")
        return ch


@dataclass
class MultiplayerConfig:
    """联机社交层配置：单机存档下全部不生效（meta.multiplayer 为 null）。"""

    enabled: bool = True
    default_mode: str = "hybrid"
    quick_chat_reply: bool = True
    max_chat_replies_per_day: int = 30
    world_sync_interval_sec: int = 120
    p0_sleep_clock: int = 2420
    allow_propose: bool = False

    @property
    def normalized_mode(self) -> str:
        mode = str(self.default_mode or "hybrid").strip().lower()
        return mode if mode in ("solo", "hybrid", "command") else "hybrid"


@dataclass
class StardewConfig:
    enabled: bool = False
    auto_start: bool = False

    rest_url: str = "http://127.0.0.1:8766"
    save_name: str = ""
    poll_interval: float = 2.0
    world_data_dir: str = ""

    wt_url: str = "http://127.0.0.1:8089/v1/chat/completions"
    wt_model: str = "world-translator-v3"
    wt_timeout_sec: float = 60.0
    wt_constrained_decoding: bool = True
    wt_auto_start: bool = True
    wt_launch_command: str = ""
    wt_start_timeout_sec: float = 120.0
    md_onnx_path: str = "checkpoints/movedecision_v3/movedecision_2d.onnx"
    md_mode: str = "hybrid"

    llm_decision: bool = True
    max_llm_calls_per_day: int = 40
    ui_extra_llm_calls: int = 6
    p0_health_ratio: float = 0.25
    p0_energy_min: int = 8
    p0_sleep_clock: int = 2500

    share: ShareConfig = field(default_factory=ShareConfig)
    multiplayer: MultiplayerConfig = field(default_factory=MultiplayerConfig)

    audit_log: bool = False
    audit_log_path: str = "data/audit.jsonl"

    @classmethod
    def from_dict(cls, raw: Optional[Dict[str, Any]] = None) -> "StardewConfig":
        data = dict(raw or {})
        game = _dict(data, "game")
        model = _dict(data, "model")
        agent = _dict(data, "agent")
        share = _dict(data, "share")
        share_events = _dict(share, "events")
        debug = _dict(data, "debug")
        multiplayer = _dict(data, "multiplayer")

        def pick(section: Dict[str, Any], key: str, legacy_key: str = "") -> Any:
            if key in section and section[key] is not None:
                return section[key]
            if legacy_key and legacy_key in data and data[legacy_key] is not None:
                return data[legacy_key]
            return None

        md_mode = _str(pick(model, "md_mode", "movedecision_mode"), "hybrid").lower()
        if md_mode not in ("hybrid", "model"):
            md_mode = "hybrid"

        events = {
            k: _bool(share_events.get(k), default)
            for k, default in DEFAULT_SHARE_EVENTS.items()
        }

        share_cfg = ShareConfig(
            enabled=_bool(share.get("enabled"), True),
            cooldown_sec=_int(pick(share, "cooldown_sec", "share_cooldown_sec"), 600, 30, 86400),
            max_per_day=_int(share.get("max_per_day"), 8, 1, 50),
            max_chars=_int(share.get("max_chars"), 32, 8, 120),
            voice_enabled=_bool(share.get("voice_enabled"), True),
            qq_enabled=_bool(share.get("qq_enabled"), False),
            qq_groups=_str_list(share.get("qq_groups")),
            qq_users=_str_list(share.get("qq_users")),
            qq_with_screenshot=_bool(share.get("qq_with_screenshot"), True),
            events=events,
        )

        mp_cfg = MultiplayerConfig(
            enabled=_bool(multiplayer.get("enabled"), True),
            default_mode=_str(multiplayer.get("default_mode"), "hybrid").lower() or "hybrid",
            quick_chat_reply=_bool(multiplayer.get("quick_chat_reply"), True),
            max_chat_replies_per_day=_int(multiplayer.get("max_chat_replies_per_day"), 30, 1, 500),
            world_sync_interval_sec=_int(multiplayer.get("world_sync_interval_sec"), 120, 5, 600),
            p0_sleep_clock=_int(multiplayer.get("p0_sleep_clock"), 2420, 2200, 2550),
            allow_propose=_bool(multiplayer.get("allow_propose"), False),
        )
        if mp_cfg.default_mode not in ("solo", "hybrid", "command"):
            mp_cfg.default_mode = "hybrid"

        return cls(
            enabled=_bool(data.get("enabled"), False),
            auto_start=_bool(data.get("auto_start"), False),
            rest_url=_str(pick(game, "rest_url", "game_rest_url"), "http://127.0.0.1:8766") or "http://127.0.0.1:8766",
            save_name=_str(pick(game, "save_name", "save_name"), ""),
            poll_interval=_float(pick(game, "poll_interval", "poll_interval"), 2.0, 0.5, 10.0),
            world_data_dir=_str(pick(game, "world_data_dir", "world_data_dir"), ""),
            wt_url=_str(pick(model, "wt_url", "world_translator_url"), "http://127.0.0.1:8089/v1/chat/completions"),
            wt_model=_str(pick(model, "wt_model", "world_translator_model"), "world-translator-v3") or "world-translator-v3",
            wt_timeout_sec=_float(model.get("wt_timeout_sec"), 60.0, 5.0, 300.0),
            wt_constrained_decoding=_bool(model.get("wt_constrained_decoding"), True),
            wt_auto_start=_bool(model.get("wt_auto_start"), True),
            wt_launch_command=_str(model.get("wt_launch_command"), ""),
            wt_start_timeout_sec=_float(model.get("wt_start_timeout_sec"), 120.0, 10.0, 600.0),
            md_onnx_path=_str(pick(model, "md_onnx_path", "movedecision_onnx_path"),
                              "checkpoints/movedecision_v3/movedecision_2d.onnx"),
            md_mode=md_mode,
            llm_decision=_bool(pick(agent, "llm_decision", "llm_decision"), True),
            max_llm_calls_per_day=_int(pick(agent, "max_llm_calls_per_day", "max_llm_calls_per_day"), 40, 1, 200),
            ui_extra_llm_calls=_int(agent.get("ui_extra_llm_calls"), 6, 0, 50),
            p0_health_ratio=_float(agent.get("p0_health_ratio"), 0.25, 0.05, 0.6),
            p0_energy_min=_int(agent.get("p0_energy_min"), 8, 0, 50),
            p0_sleep_clock=_int(agent.get("p0_sleep_clock"), 2500, 2200, 2550),
            share=share_cfg,
            multiplayer=mp_cfg,
            audit_log=_bool(debug.get("audit_log"), False),
            audit_log_path=_str(debug.get("audit_log_path"), "data/audit.jsonl") or "data/audit.jsonl",
        )

    def resolve_path(self, rel_or_abs: str, base_dir: Optional[Path] = None) -> Path:
        p = Path(rel_or_abs)
        if p.is_absolute():
            return p
        return (base_dir or PLUGIN_ROOT) / p


def load_plugin_config_raw(plugin_dir: Optional[Path] = None) -> Dict[str, Any]:
    """返回 config.yml 的原始嵌套字典。

    StardewAgentController 内部用 StardewConfig.from_dict(self.config) 自行解析，
    因此需要把完整配置以 raw dict 形态透传，而不是只给一两个键。
    """
    root = Path(plugin_dir) if plugin_dir else PLUGIN_ROOT
    cfg_file = root / "config.yml"
    if not cfg_file.is_file():
        return {}
    try:
        import yaml

        loaded = yaml.safe_load(cfg_file.read_text(encoding="utf-8-sig"))
        return loaded if isinstance(loaded, dict) else {}
    except Exception:
        return {}


def load_plugin_config(plugin_dir: Optional[Path] = None) -> StardewConfig:
    return StardewConfig.from_dict(load_plugin_config_raw(plugin_dir))
