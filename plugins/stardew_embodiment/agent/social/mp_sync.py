"""联机热同步与 WT 透明边界。

职责：
1. 从 ``/state.meta.multiplayer`` 读联机状态面（队友 / 多小屋 / 聊天 / 就绪对话框）；
2. 进档、跨天、切回农场或每 N 秒热覆盖 ``WorldData`` 的农场与全部小屋室内网格、
   以及 ``/world/world_graph`` 的连通图（不同农场模板 + 队友随时建屋/收菜都能跟上）；
3. 给 WTv3.1 做透明边界：客机在自己小屋时临时把它当成 FarmHouse；
   在别人屋里时拒绝走单机 WT；WT 输出的 FarmHouse 目的地再映射回自己的小屋。

单机存档 ``meta.multiplayer`` 为 null 时本模块全部短路。
"""
from __future__ import annotations

import threading
import time
from typing import Any, Dict, List, Optional

from ..perception.world_index import MapInfo

DEFAULT_SYNC_INTERVAL = 120.0
_OWN_HOME_HINTS = ("my_cabin", "my", "mine", "home", "我的小屋", "自己家", "我家", "小屋")
_HOST_HOME_HINTS = ("host_house", "host", "主机", "房主", "主居家")
_ANY_HOME_HINTS = ("nearest", "any", "就近", "随便")
_AUTO_SERVER_TOKENS = (
    "!event", "!sleep", "!pause", "!unpause", "!ready", "!help", "!festival",
    "always on server", "will begin in", "type !", "输入!", "输入 !",
    "自动挂机", "服务器将在", "server bot",
)


def is_auto_server_broadcast(text: str) -> bool:
    """识别 Always On Server 等自动挂机主机发出的系统播报，避免把脚本公告当真人催促。"""
    low = str(text or "").strip().lower()
    if not low:
        return False
    return any(tok in low for tok in _AUTO_SERVER_TOKENS)


class MultiplayerSync:
    """联机状态缓存 + 世界热同步 + FarmHouse 语义映射。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.settings: Any = None
        self._meta: Dict[str, Any] = {}
        self._last_sync = 0.0
        self._last_day = ""
        self._last_map = ""
        self._last_sync_error = ""
        self._synced_maps: List[str] = []
        self._chat_seq = -1
        self._seen_chat: List[str] = []
        self._brief_chat_day = ""
        self._brief_seen_chat: List[str] = []
        self._brief_recent_read: List[str] = []

    # ───────────────────────── 状态面 ─────────────────────────

    @property
    def enabled(self) -> bool:
        """配置里的总开关（默认开）。"""
        return bool(getattr(self.settings, "enabled", True))

    def update(self, meta: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        """每 tick 用最新 meta 刷新联机状态面。"""
        raw = (meta or {}).get("multiplayer") if isinstance(meta, dict) else None
        with self._lock:
            self._meta = dict(raw) if isinstance(raw, dict) else {}
            return dict(self._meta)

    @property
    def info(self) -> Dict[str, Any]:
        with self._lock:
            return dict(self._meta)

    @property
    def active(self) -> bool:
        with self._lock:
            return bool(self._meta) and self.enabled

    @property
    def is_host(self) -> bool:
        return bool(self._meta.get("is_host"))

    @property
    def home_map(self) -> str:
        return str(self._meta.get("home_map") or "")

    @property
    def mode(self) -> str:
        mode = str(self._meta.get("mode") or "").strip().lower()
        if mode in ("solo", "hybrid", "command"):
            return mode
        fallback = str(getattr(self.settings, "default_mode", "hybrid") or "hybrid").strip().lower()
        return fallback if fallback in ("solo", "hybrid", "command") else "hybrid"

    @property
    def separate_wallets(self) -> bool:
        return bool(self._meta.get("separate_wallets"))

    @property
    def last_sync_error(self) -> str:
        return self._last_sync_error

    @property
    def synced_maps(self) -> List[str]:
        return list(self._synced_maps)

    def players(self) -> List[Dict[str, Any]]:
        with self._lock:
            return [dict(p) for p in (self._meta.get("players") or []) if isinstance(p, dict)]

    def houses(self) -> List[Dict[str, Any]]:
        with self._lock:
            return [dict(h) for h in (self._meta.get("houses") or []) if isinstance(h, dict)]

    def ready_check(self) -> Dict[str, Any]:
        with self._lock:
            box = self._meta.get("ready_check") or {}
            return dict(box) if isinstance(box, dict) else {}

    def chat(self) -> Dict[str, Any]:
        with self._lock:
            box = self._meta.get("chat_inbox") or {}
            return dict(box) if isinstance(box, dict) else {}

    def other_players(self) -> List[Dict[str, Any]]:
        """除自己以外的在线队友。"""
        return [p for p in self.players() if not p.get("is_me")]

    def me(self) -> Dict[str, Any]:
        for p in self.players():
            if p.get("is_me"):
                return p
        return {}

    def resolve_player(self, key: str = "") -> Optional[Dict[str, Any]]:
        """按名字/前缀找队友；省略时优先主机，其次第一个队友。"""
        others = self.other_players()
        if not others:
            return None
        name = str(key or "").strip().lower()
        if name:
            for p in others:
                if str(p.get("name") or "").lower() == name:
                    return p
            # 单字母名字（A、B）只允许全等，避免 “A in 任何名字” 的误命中
            if len(name) >= 2:
                for p in others:
                    pn = str(p.get("name") or "").lower()
                    if pn and len(pn) >= 2 and (pn in name or name in pn):
                        return p
            return None
        for p in others:
            if p.get("is_host"):
                return p
        return others[0]

    def resolve_house(self, key: str = "") -> Optional[Dict[str, Any]]:
        """按语义 ID（host_house / my_cabin / cabin_2）或房主名找房子。

        语义 ID 与“自己家/主机家”提示优先于房主名匹配，避免单字母名字（A、B）子串误命中。
        """
        houses = self.houses()
        if not houses:
            return None
        name = str(key or "").strip().lower()
        if not name:
            for h in houses:
                if h.get("is_mine"):
                    return h
            return None
        for h in houses:
            if str(h.get("id") or "").lower() == name:
                return h
        if name in _OWN_HOME_HINTS:
            for h in houses:
                if h.get("is_mine"):
                    return h
        if name in _HOST_HOME_HINTS:
            for h in houses:
                if str(h.get("id") or "") == "host_house":
                    return h
        if name in _ANY_HOME_HINTS:
            for h in houses:
                if h.get("is_mine"):
                    return h
            for h in houses:
                if str(h.get("id") or "") == "host_house":
                    return h
            return houses[0]
        for h in houses:
            owner = str(h.get("owner") or "").lower()
            if owner and (owner == name or (len(owner) >= 2 and len(name) >= 2
                                            and (owner in name or name in owner))):
                return h
        return None

    def house_for_map(self, map_name: str) -> Optional[Dict[str, Any]]:
        if not map_name:
            return None
        for h in self.houses():
            if str(h.get("map") or "") == map_name:
                return h
        return None

    def house_of_player(self, player_name: str) -> Optional[Dict[str, Any]]:
        name = str(player_name or "").strip().lower()
        if not name:
            return None
        for h in self.houses():
            if str(h.get("owner") or "").lower() == name:
                return h
        return None

    # ───────────────────────── WT 透明边界 ─────────────────────────

    def wt_map(self, cur_map: str) -> tuple[str, str]:
        """把喂给 WT 的当前地图做边界映射。

        返回 (wt_map, note)：
        - 在自己小屋：wt_map="FarmHouse"（WT 只认单机标准世界），note=own_home_as_farmhouse；
        - 在别人小屋/房间：wt_map=""，调用方必须拒绝走单机 WT；
        - 其他：原样返回。
        """
        if not self.active or not cur_map:
            return cur_map, ""
        home = self.home_map
        if home and cur_map == home:
            return ("FarmHouse" if home != "FarmHouse" else cur_map), "own_home_as_farmhouse"
        house = self.house_for_map(cur_map)
        if house and not house.get("is_mine"):
            who = house.get("owner") or house.get("id") or "队友"
            return "", (
                f"你现在在{who}的房子里（{cur_map}），单机 WT 处理不了别人家："
                "先出门（capability=\"go_map\", params={\"map\":\"Farm\"}）再规划，"
                "或者用 mp_visit_house 去别的房子"
            )
        return cur_map, ""

    def resolve_dest(self, dest_map: str) -> str:
        """WT 的“FarmHouse”在客机上必须落到自己的小屋。"""
        if not self.active or not dest_map:
            return dest_map
        if dest_map == "FarmHouse" and not self.is_host and self.home_map:
            return self.home_map
        return dest_map

    def is_logical_farmhouse(self, dest_map: str) -> bool:
        return bool(dest_map) and dest_map == "FarmHouse" and self.active and not self.is_host

    # ───────────────────────── 世界热同步 ─────────────────────────

    @property
    def last_sync_ts(self) -> float:
        """最近一次真正执行热同步的时间戳（0 表示还没同步过）。"""
        return float(self._last_sync)

    def maybe_sync(self, rest: Any, world: Any = None, wt: Any = None,
                   meta: Optional[Dict[str, Any]] = None, force: bool = False) -> Dict[str, Any]:
        """按间隔/跨天热同步农场与全部小屋网格；失败只记错，不影响主循环。

        平时只在玩家位于 Farm / 自己小屋 / FarmHouse 且超过 interval 时刷新当前图，
        不再因为“过了一次门”就整图重拉并清空缓存（那是切图卡顿的根源）。
        """
        if not self.active:
            return {"ok": True, "skipped": "solo_or_disabled"}
        meta = meta or {}
        game = meta.get("game") or {}
        day = f"{game.get('year')}-{game.get('season')}-{game.get('day')}"
        cur = str((meta.get("player") or {}).get("location") or "")
        interval = float(getattr(self.settings, "world_sync_interval_sec", DEFAULT_SYNC_INTERVAL) or DEFAULT_SYNC_INTERVAL)
        now = time.time()
        home = self.home_map
        home_like = bool(cur) and (cur in ("Farm", "FarmHouse") or (home and cur == home))
        with self._lock:
            fresh = (now - self._last_sync) < interval
            day_changed = day != self._last_day
            if not force and not day_changed and (fresh or not home_like):
                # fresh：还没到周期；off_home：在镇/矿洞/商店等非家地图，别为了过门重拉全图。
                return {"ok": True, "skipped": "fresh" if fresh else "off_home"}

        errors: List[str] = []
        names = self._sync_targets(world, cur)
        # 全量图/全部小屋只在首次、跨天或显式 force 时拉；平时只刷新当前所在的 1 张图。
        # 以前切一次门就串行重拉 Farm + 8 个 Cellar + 全部小屋，直接把游戏主线程锁死。
        if force or day_changed:
            graph_ok = self._sync_graph(rest, world, errors)
            maps_ok = self._sync_maps(rest, world, names, errors)
            synced = list(names)
        else:
            graph_ok = False
            refresh = [cur] if cur else names[:1]
            maps_ok = self._sync_maps(rest, world, refresh, errors)
            synced = list(refresh)
        if maps_ok:
            self._invalidate_caches(world, wt, rest)
        with self._lock:
            self._last_sync = now
            self._last_day = day
            self._last_map = cur
            self._last_sync_error = "；".join(errors[:3])
            if maps_ok:
                self._synced_maps = list(synced)
        return {
            "ok": bool(graph_ok or maps_ok),
            "graph": bool(graph_ok),
            "maps": list(synced) if maps_ok else [],
            "errors": errors[:5],
        }

    def _sync_targets(self, world: Any, cur_map: str) -> List[str]:
        """联机热同步只拿 Farm + 当前地图 + 自己家/主机家，不再全量扫 Cellar/全部小屋。"""
        names: List[str] = ["Farm"]
        if cur_map:
            names.append(cur_map)
        for h in self.houses():
            m = str(h.get("map") or "").strip()
            if not m:
                continue
            if h.get("is_mine") or str(h.get("id") or "") == "host_house":
                names.append(m)
        out: List[str] = []
        for n in names:
            if n and n not in out:
                out.append(n)
        return out

    def _sync_graph(self, rest: Any, world: Any, errors: List[str]) -> bool:
        if world is None:
            return False
        try:
            payload = rest.world_graph()
        except Exception as exc:  # noqa: BLE001 - 同步失败不能打穿控制循环
            errors.append(f"world_graph 同步失败：{type(exc).__name__}: {exc}")
            return False
        nodes = list(payload.get("nodes") or [])
        edges = list(payload.get("edges") or [])
        if not nodes:
            errors.append("world_graph 返回空节点表")
            return False
        try:
            world.graph_nodes = nodes
            world.graph_edges = edges
            world._build_adjacency()
        except Exception as exc:  # noqa: BLE001
            errors.append(f"world_graph 应用失败：{type(exc).__name__}: {exc}")
            return False
        return True

    def _sync_maps(self, rest: Any, world: Any, names: List[str], errors: List[str]) -> bool:
        if world is None:
            return False
        ok = False
        for name in names:
            try:
                payload = rest.location(name, passability=True)
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{name} 网格同步失败：{type(exc).__name__}: {exc}")
                continue
            if not isinstance(payload, dict) or not payload:
                errors.append(f"{name} 网格为空")
                continue
            width = int(payload.get("width") or 0)
            height = int(payload.get("height") or 0)
            if not (width and height):
                errors.append(f"{name} 网格尺寸为 0")
                continue
            try:
                world._maps[name] = payload
                world.locations[name] = MapInfo(
                    name=name,
                    display=str(payload.get("display") or ""),
                    type=str(payload.get("type") or ""),
                    outdoors=bool(payload.get("outdoors")),
                    width=width,
                    height=height,
                )
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{name} 网格写入失败：{type(exc).__name__}: {exc}")
                continue
            try:
                marker = getattr(world, "mark_synced", None)
                if callable(marker):
                    marker(name)
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{name} 同步时间戳写入失败：{type(exc).__name__}: {exc}")
            ok = True
        return ok

    def _invalidate_caches(self, world: Any, wt: Any, rest: Any) -> None:
        """队友随时放箱/收菜/建屋：把静态缓存全部失效。"""
        if world is not None:
            try:
                world._crop_index = None
                world._forage_index = None
                world._farm_plots_cache.clear()
            except Exception:
                pass
        index = getattr(wt, "world_index", None) if wt is not None else None
        if index is not None:
            try:
                index.invalidate()
            except Exception:
                pass
        try:
            rest.clear_location_cache()
        except Exception:
            pass

    # ───────────────────────── 聊天增量 ─────────────────────────

    def reset_daily_chat(self) -> None:
        """跨天清空已读/未读聊天记忆，防止昨天的旧话带偏新一天。"""
        with self._lock:
            self._seen_chat = []
            self._brief_seen_chat = []
            self._brief_recent_read = []

    def mark_chat_replied(self) -> None:
        """发出 mp_say 或快回后，把当前可见的聊天全部记为已读，不再作为 unread 反复呈现。"""
        box = self.chat()
        lines = [str(x) for x in (box.get("unread") or []) if str(x).strip()]
        if not lines:
            return
        with self._lock:
            for line in lines:
                if line not in self._brief_seen_chat:
                    self._brief_seen_chat.append(line)
                if line not in self._brief_recent_read:
                    self._brief_recent_read.append(line)
            self._brief_seen_chat = self._brief_seen_chat[-40:]
            self._brief_recent_read = self._brief_recent_read[-3:]

    def commit_brief_chat(self, lines: List[str], day_stamp: str = "") -> None:
        """在主 LLM 真正成功收到并消费本次状态简报后，把对应 unread 正式标记为已读。"""
        clean = [str(x) for x in (lines or []) if str(x).strip()]
        if not clean:
            return
        with self._lock:
            if day_stamp and self._brief_chat_day and day_stamp != self._brief_chat_day:
                self._brief_seen_chat = []
                self._brief_recent_read = []
            if day_stamp:
                self._brief_chat_day = day_stamp
            for ln in clean:
                if ln not in self._brief_seen_chat:
                    self._brief_seen_chat.append(ln)
                if ln not in self._brief_recent_read:
                    self._brief_recent_read.append(ln)
            self._brief_seen_chat = self._brief_seen_chat[-40:]
            self._brief_recent_read = self._brief_recent_read[-6:]

    def chat_for_brief(self, day_stamp: str = "", commit: bool = False) -> Dict[str, Any]:
        """给主 LLM 状态简报用的聊天箱：默认只读（不吞未读），仅 commit=True 或后续 commit_brief_chat 时转入 recent_read。"""
        box = self.chat()
        try:
            seq = int(box.get("seq") or 0)
        except (TypeError, ValueError):
            seq = 0
        raw_lines = [str(x) for x in (box.get("unread") or []) if str(x).strip()]
        with self._lock:
            if day_stamp and self._brief_chat_day and day_stamp != self._brief_chat_day:
                self._brief_seen_chat = []
                self._brief_recent_read = []
            if day_stamp:
                self._brief_chat_day = day_stamp
            new_unread = [ln for ln in raw_lines if ln not in self._brief_seen_chat]
            prev_read = [ln for ln in self._brief_recent_read if ln not in new_unread][-3:]
            if commit and new_unread:
                for ln in new_unread:
                    self._brief_seen_chat.append(ln)
                    if ln not in self._brief_recent_read:
                        self._brief_recent_read.append(ln)
                self._brief_seen_chat = self._brief_seen_chat[-40:]
                self._brief_recent_read = self._brief_recent_read[-6:]
        return {
            "seq": seq,
            "unread": new_unread,
            "recent_read": prev_read,
        }

    def drain_new_chat(self) -> List[str]:
        """返回自上次调用以来新出现的队友聊天（同一条只给一次）。"""
        box = self.chat()
        try:
            seq = int(box.get("seq") or 0)
        except (TypeError, ValueError):
            seq = 0
        unread = [str(x) for x in (box.get("unread") or []) if str(x).strip()]
        with self._lock:
            if seq == self._chat_seq:
                return []
            if seq < self._chat_seq:
                # 读了别的存档 / 游戏重启：清掉去重表
                self._seen_chat = []
            self._chat_seq = seq
            new = [line for line in unread if line not in self._seen_chat]
            self._seen_chat = unread[-12:]
        return new


_GLOBAL: Optional[MultiplayerSync] = None
_GLOBAL_LOCK = threading.Lock()

# 长循环（跟随/汇合）用的中止检查：controller 注册，读 meta 判断停止/保命红线
_ABORT_CHECK: Any = None


def set_abort_check(fn: Any) -> None:
    """注册联机长循环的中止检查回调：fn(meta) -> 中止原因（空串表示继续）。"""
    global _ABORT_CHECK
    _ABORT_CHECK = fn


def abort_reason(meta: Optional[Dict[str, Any]]) -> str:
    """长循环每轮调用：返回非空表示必须立刻停下（停止游玩 / 血线 / 强睡时间）。"""
    if _ABORT_CHECK is None:
        return ""
    try:
        return str(_ABORT_CHECK(meta or {}) or "")
    except Exception:  # noqa: BLE001 - 检查失败按“继续”处理
        return ""


def get_mp_sync() -> MultiplayerSync:
    """进程级联机状态单例（插件/控制器/执行器共用）。"""
    global _GLOBAL
    if _GLOBAL is None:
        with _GLOBAL_LOCK:
            if _GLOBAL is None:
                _GLOBAL = MultiplayerSync()
    return _GLOBAL


def configure_mp(cfg: Any) -> MultiplayerSync:
    """把 StardewConfig.multiplayer 交给单例。"""
    sync = get_mp_sync()
    sync.settings = cfg
    return sync


def mp_is_active() -> bool:
    return get_mp_sync().active


def mp_home_map(default: str = "FarmHouse") -> str:
    """联机时的“家”；单机回退到 FarmHouse。"""
    sync = get_mp_sync()
    if sync.active and sync.home_map:
        return sync.home_map
    return default
