from __future__ import annotations

import json
import os
import re
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

MINE_RE = re.compile(r"(?:UndergroundMine|MineShaft)(\d+)", re.IGNORECASE)
SKILL_CN = {
    "farming": "耕种",
    "mining": "采矿",
    "foraging": "采集",
    "fishing": "钓鱼",
    "combat": "战斗",
}
MINE_MILESTONES = (5, 10, 20, 40, 60, 80, 100, 120)
DEFAULT_STATE_FILE = Path(__file__).resolve().parents[2] / "data" / "moments_state.json"


def safe_interior_maps() -> set:
    """「跑进室内就安全」的地点集合：单机标准室内 + 联机时自己的/队友的小屋。"""
    safe = {"Mine", "Mountain", "Farm", "FarmHouse", "Town", "Hospital"}
    try:
        from ..social.mp_sync import get_mp_sync

        mp = get_mp_sync()
        if mp.active:
            if mp.home_map:
                safe.add(mp.home_map)
            for h in mp.houses():
                name = str(h.get("map") or "")
                if name:
                    safe.add(name)
    except Exception:  # noqa: BLE001 - 联机状态读不到不影响判定
        pass
    return safe


def _atomic_write(path: Path, payload: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    finally:
        try:
            if os.path.exists(tmp):
                os.unlink(tmp)
        except OSError:
            pass


class MomentDetector:
    """基于状态差分与动作结果的候选重大时刻检测器（只产出事实候选，不做分享决策）。"""

    def __init__(self, state_path: Optional[Path] = None,
                 enabled_events: Optional[Dict[str, bool]] = None,
                 danger_health_ratio: float = 0.25) -> None:
        self.path = Path(state_path) if state_path else DEFAULT_STATE_FILE
        self.enabled_events = dict(enabled_events or {})
        self.danger_health_ratio = float(danger_health_ratio or 0.25)
        self._lock = threading.RLock()
        self._initialized = False
        self._save_key = ""
        self._known_npcs: set = set()
        self._skills: Dict[str, int] = {}
        self._inventory_slots: int = 0
        self._buildings: int = 0
        self._max_mine_floor: int = 0
        self._last_passed_out: bool = False
        self._in_danger: bool = False
        self._danger_min_hp: int = 0
        self._danger_max_hp: int = 0
        self._danger_location: str = ""
        self._recent: List[Dict[str, Any]] = []
        self._load()

    def _allow(self, kind: str) -> bool:
        return bool(self.enabled_events.get(kind, True))

    def _load(self) -> None:
        if not self.path.is_file():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except Exception:
            return
        if not isinstance(data, dict):
            return
        self._save_key = str(data.get("save_key") or "")
        self._known_npcs = {str(x) for x in (data.get("known_npcs") or []) if str(x).strip()}
        self._skills = {str(k): int(v) for k, v in (data.get("skills") or {}).items()}
        self._inventory_slots = int(data.get("inventory_slots") or 0)
        self._buildings = int(data.get("buildings") or 0)
        self._max_mine_floor = int(data.get("max_mine_floor") or 0)

    def _save(self) -> None:
        try:
            _atomic_write(self.path, {
                "save_key": self._save_key,
                "known_npcs": sorted(self._known_npcs),
                "skills": dict(self._skills),
                "inventory_slots": self._inventory_slots,
                "buildings": self._buildings,
                "max_mine_floor": self._max_mine_floor,
            })
        except Exception:
            pass

    def _make(self, kind: str, fact: str, location: str, day_stamp: str,
              clock: str, urgent: bool = False) -> Dict[str, Any]:
        ev = {
            "kind": kind,
            "fact": fact,
            "location": location,
            "day_stamp": day_stamp,
            "clock": clock,
            "urgent": bool(urgent),
            "ts": round(time.time(), 3),
        }
        self._recent.append(ev)
        del self._recent[:-10]
        return ev

    def recent_moments(self, limit: int = 5) -> List[Dict[str, Any]]:
        with self._lock:
            return [dict(m) for m in self._recent[-int(limit or 5):]]

    def mark_danger(self, health: int, max_health: int, location: str) -> None:
        with self._lock:
            self._in_danger = True
            self._danger_min_hp = min(self._danger_min_hp, health) if self._danger_min_hp > 0 else health
            self._danger_max_hp = max(1, max_health)
            self._danger_location = location

    def observe_state(self, meta: Dict[str, Any], day_stamp: str = "", clock: str = "",
                      knocked_out: bool = False) -> List[Dict[str, Any]]:
        player = meta.get("player") or {}
        farm = meta.get("farm") or {}
        loc = str(player.get("location") or "")
        skills_raw = player.get("skills") or {}
        skills = {str(k): int(v or 0) for k, v in skills_raw.items()} if isinstance(skills_raw, dict) else {}
        slots = int(player.get("inventory_slots") or 0)
        buildings = int(farm.get("buildings") or 0)
        health = int(player.get("health") or 0)
        max_health = max(1, int(player.get("max_health") or 1))
        passed_out = bool(player.get("passed_out"))
        in_mine = bool(MINE_RE.search(loc))
        mine_m = MINE_RE.search(loc)
        mine_floor = int(mine_m.group(1)) if mine_m else 0

        moments: List[Dict[str, Any]] = []
        dirty = False

        with self._lock:
            if not self._initialized:
                self._initialized = True
                if not self._skills and skills:
                    self._skills = dict(skills)
                    dirty = True
                if not self._inventory_slots and slots > 0:
                    self._inventory_slots = slots
                    dirty = True
                if not self._buildings and buildings > 0:
                    self._buildings = buildings
                    dirty = True
                if mine_floor > self._max_mine_floor:
                    self._max_mine_floor = mine_floor
                    dirty = True
                self._last_passed_out = passed_out
                if dirty:
                    self._save()
                return []

            for k, lvl in skills.items():
                prev = self._skills.get(k)
                if prev is not None and lvl > prev:
                    self._skills[k] = lvl
                    dirty = True
                    if self._allow("upgrade"):
                        cn = SKILL_CN.get(k, k)
                        moments.append(self._make(
                            "upgrade", f"{cn}技能升到了 {lvl} 级", loc, day_stamp, clock,
                        ))
                elif prev is None:
                    self._skills[k] = lvl
                    dirty = True

            if slots > self._inventory_slots > 0:
                prev_slots = self._inventory_slots
                self._inventory_slots = slots
                dirty = True
                if self._allow("upgrade"):
                    moments.append(self._make(
                        "upgrade", f"背包从 {prev_slots} 格扩容到了 {slots} 格", loc, day_stamp, clock,
                    ))
            elif slots > 0 and self._inventory_slots == 0:
                self._inventory_slots = slots
                dirty = True

            if buildings > self._buildings > 0:
                self._buildings = buildings
                dirty = True
                if self._allow("upgrade"):
                    moments.append(self._make(
                        "upgrade", f"农场新增了建筑（当前共 {buildings} 座）", loc, day_stamp, clock,
                    ))
            elif buildings > 0 and self._buildings == 0:
                self._buildings = buildings
                dirty = True

            if mine_floor > self._max_mine_floor:
                prev_floor = self._max_mine_floor
                self._max_mine_floor = mine_floor
                dirty = True
                hit = [m for m in MINE_MILESTONES if prev_floor < m <= mine_floor]
                if hit and self._allow("milestone"):
                    moments.append(self._make(
                        "milestone", f"第一次探索到矿洞第 {hit[-1]} 层", loc, day_stamp, clock,
                    ))

            defeated_now = (passed_out and not self._last_passed_out) or knocked_out
            self._last_passed_out = passed_out
            if defeated_now:
                self._in_danger = False
                self._danger_min_hp = 0
                if self._allow("defeated"):
                    reason = "在矿洞被打晕或体力耗尽昏倒后被送回" if in_mine or self._danger_location.startswith(("UndergroundMine", "MineShaft")) else "不小心昏倒了"
                    moments.append(self._make(
                        "defeated", f"{reason}，醒来在 {loc}", loc, day_stamp, clock, urgent=True,
                    ))
            else:
                if health > 0 and health <= max_health * self.danger_health_ratio:
                    self._in_danger = True
                    self._danger_min_hp = min(self._danger_min_hp, health) if self._danger_min_hp > 0 else health
                    self._danger_max_hp = max_health
                    if in_mine or not self._danger_location:
                        self._danger_location = loc
                elif self._in_danger and not in_mine and health > 0 and loc in safe_interior_maps():
                    min_hp = self._danger_min_hp or health
                    max_hp = self._danger_max_hp or max_health
                    origin = self._danger_location or "矿洞"
                    self._in_danger = False
                    self._danger_min_hp = 0
                    self._danger_location = ""
                    if self._allow("narrow_escape"):
                        moments.append(self._make(
                            "narrow_escape",
                            f"刚才在 {origin} 最低只剩 {min_hp}/{max_hp} 血，惊险逃回到了 {loc}",
                            loc, day_stamp, clock, urgent=True,
                        ))

            if dirty:
                self._save()
        return moments

    def observe_action(self, step: Any, result: Any, location: str = "",
                       day_stamp: str = "", clock: str = "") -> List[Dict[str, Any]]:
        if not getattr(result, "ok", False):
            return []
        moments: List[Dict[str, Any]] = []
        hint = getattr(step, "target_hint", None)
        kind = str(getattr(hint, "kind", "") or "")
        params = getattr(step, "params", None) or {}
        cap = str(params.get("capability") or "")
        action = str(getattr(result, "action", "") or "")
        msg = str(getattr(result, "message", "") or "").strip()

        with self._lock:
            if kind == "npc" or cap == "give_gift":
                npc_name = str(params.get("npc") or getattr(hint, "name", "") or "").strip()
                if npc_name and npc_name not in self._known_npcs:
                    self._known_npcs.add(npc_name)
                    self._save()
                    if self._allow("new_friend"):
                        moments.append(self._make(
                            "new_friend", f"在 {location or '镇上'} 第一次认识了新伙伴 {npc_name}",
                            location, day_stamp, clock,
                        ))
            elif cap in ("upgrade_tool", "upgrade_house", "build") or action in ("upgrade_tool", "upgrade_house", "build"):
                if self._allow("upgrade"):
                    detail = msg[:60] if msg else (cap or action)
                    moments.append(self._make(
                        "upgrade", f"完成了一项升级/建造：{detail}", location, day_stamp, clock,
                    ))
        return moments
