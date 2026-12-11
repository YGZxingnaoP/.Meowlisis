"""联机社交能力（capability=mp_*）：全部走 Mod 原语 + MD 移动，0 次调用 WT。

设计边界：
- 只处理"队友 / 多小屋 / 聊天同步"这类单机 WT 不认识的事件；
- 跨图与贴身一律用 TravelMD / MoveDecision，不在模组里重新实现寻路；
- 单机存档直接返回失败说明，不消耗任何资源。
"""
from __future__ import annotations

import time
from typing import Any, Dict, Optional

from ..execution.exec_types import ExecResult, ProgressFn
from .mp_sync import abort_reason, get_mp_sync

MP_CAPABILITIES = (
    "mp_say", "mp_set_mode", "mp_meet_player", "mp_follow", "mp_visit_house",
    "mp_rest_in_bed", "mp_sleep", "mp_wait_chat", "mp_propose", "mp_status",
)


def _fail(res: ExecResult, reason: str) -> ExecResult:
    res.ok = False
    res.needs_escalation = True
    res.message = str(reason)[:400]
    res.escalation_reason = str(reason)[:300]
    return res


def _run(executor, mode: str, tool: str, args: Dict[str, Any], timeout: float = 120.0) -> ExecResult:
    res = ExecResult(mode=mode, action=tool)
    if executor is None:
        return _fail(res, "执行器未装配，无法执行联机动作")
    ack = executor._command(tool, args, timeout=timeout)
    res.steps += 1
    res.ok = bool(ack.get("ok"))
    res.message = str(ack.get("result") or ack.get("reason") or "")[:500]
    if not res.ok:
        res.needs_escalation = True
        res.escalation_reason = f"{tool} 失败：{res.message[:260]}"
    return res


def _require_mp(res: ExecResult) -> Optional[ExecResult]:
    sync = get_mp_sync()
    if not sync.active:
        return _fail(res, "当前是单机存档（meta.multiplayer 为空），mp_* 联机能力不可用")
    return None


def _clamp(value: Any, low: int, high: int, default: int) -> int:
    try:
        out = int(value)
    except (TypeError, ValueError):
        out = default
    return max(low, min(high, out))


def _house_label(house: Dict[str, Any]) -> str:
    owner = str(house.get("owner") or "")
    hid = str(house.get("id") or "")
    if house.get("is_mine"):
        return "自己家"
    if hid == "host_house":
        return f"主居家（{owner or '主机'}）"
    return f"{owner or hid}家"


def _houses_brief(sync) -> str:
    parts = []
    for h in sync.houses():
        door = h.get("door") or [-1, -1]
        parts.append(f"{h.get('id')}（{_house_label(h)}，{h.get('map') or '未加载'}，门[{door[0]},{door[1]}]）")
    return "；".join(parts) or "（还没有房子信息）"


def _travel_exact(executor, dest_map: str, res: ExecResult, progress: Optional[ProgressFn]) -> bool:
    """按真实地图名跨图（不做 FarmHouse→自己小屋 的语义替换）。"""
    return bool(executor._travel(dest_map, res, progress, exact_map=True))


def _meet_rounds(executor, target_name: str, max_rounds: int,
                 progress: Optional[ProgressFn]) -> Dict[str, Any]:
    """反复读实时队友位置 → 跨图/贴近；返回最后一次状态。"""
    sync = get_mp_sync()
    state: Dict[str, Any] = {"ok": False, "reason": "没找到队友"}
    for _ in range(max(1, max_rounds)):
        meta = executor._meta()
        blocked = abort_reason(meta)
        if blocked:
            return {"ok": False, "reason": f"中止：{blocked}"}
        sync.update(meta)
        target = sync.resolve_player(target_name)
        if not target:
            return {"ok": False, "reason": f"队友 {target_name} 不在线"}
        tmap = str(target.get("map") or "")
        pos = target.get("pos") or []
        if not tmap or len(pos) < 2:
            state = {"ok": False, "reason": f"{target_name} 的位置未知"}
            time.sleep(0.5)
            continue
        cur_map = executor._map(meta)
        tile = (int(pos[0]), int(pos[1]))
        if tmap != cur_map:
            if progress:
                progress(f"{target_name} 在 {tmap}，先过去")
            res = ExecResult(mode="mp_meet")
            if not _travel_exact(executor, tmap, res, progress):
                return {"ok": False, "reason": res.message or f"去 {tmap} 失败"}
            continue
        me = executor._pos(executor._meta())
        if abs(me[0] - tile[0]) + abs(me[1] - tile[1]) <= 1:
            return {"ok": True, "reason": f"已经到 {target_name} 旁边", "map": tmap, "pos": tile}
        stand = executor._adjacent_stand(tmap, tile)
        if stand is None:
            state = {"ok": False, "reason": f"{target_name} 周围没有可站格（{tmap}{tile}）"}
            break
        res = ExecResult(mode="mp_meet")
        if not executor._walk_to(stand, res, progress):
            state = {"ok": False, "reason": res.message or f"走不到 {target_name} 旁边"}
            if res.needs_escalation:
                break
            continue
        # _walk_to 成功 = 已经站到目标旁边，不再多走
        return {"ok": True, "reason": f"已经到 {target_name} 旁边", "map": tmap, "pos": tile}
    return state


# ───────────────────────── 能力实现 ─────────────────────────


def mp_say(executor, text: str = "") -> ExecResult:
    res = ExecResult(mode="mp_say", action="say")
    blocked = _require_mp(res)
    if blocked:
        return blocked
    text = str(text or "").strip()
    if not text:
        return _fail(res, "mp_say 需要 text")
    out = _run(executor, "mp_say", "say", {"text": text[:300]}, timeout=30.0)
    if out.ok:
        get_mp_sync().mark_chat_replied()
    return out


def mp_set_mode(executor, mode: str = "") -> ExecResult:
    res = ExecResult(mode="mp_set_mode", action="set_mode")
    blocked = _require_mp(res)
    if blocked:
        return blocked
    mode = str(mode or "").strip().lower()
    if mode not in ("solo", "hybrid", "command"):
        return _fail(res, f"mode 只能是 solo / hybrid / command，收到 {mode!r}")
    return _run(executor, "mp_set_mode", "set_mode", {"mode": mode}, timeout=30.0)


def mp_meet_player(executor, rest, world, player: str = "",
                   progress: Optional[ProgressFn] = None) -> ExecResult:
    res = ExecResult(mode="mp_meet_player", action="meet_player")
    blocked = _require_mp(res)
    if blocked:
        return blocked
    sync = get_mp_sync()
    target = sync.resolve_player(player)
    if not target:
        return _fail(res, f"没有找到队友 {player or '（默认主机/第一个队友）'}")
    name = str(target.get("name") or "")
    if progress:
        progress(f"去找队友 {name}")
    state = _meet_rounds(executor, name, 6, progress)
    res.steps += 1
    res.ok = bool(state.get("ok"))
    res.message = str(state.get("reason") or "")[:300]
    if not res.ok:
        res.needs_escalation = True
        res.escalation_reason = f"汇合 {name} 失败：{res.message}"
    return res


def mp_follow(executor, rest, world, player: str = "", seconds: Any = 120,
              progress: Optional[ProgressFn] = None) -> ExecResult:
    res = ExecResult(mode="mp_follow", action="follow")
    blocked = _require_mp(res)
    if blocked:
        return blocked
    sync = get_mp_sync()
    target = sync.resolve_player(player)
    if not target:
        return _fail(res, f"没有找到队友 {player or '（默认主机/第一个队友）'}")
    name = str(target.get("name") or "")
    seconds = _clamp(seconds, 10, 600, 120)
    deadline = time.time() + seconds
    base_seq = int(sync.chat().get("seq") or 0)
    while time.time() < deadline:
        if int(sync.chat().get("seq") or 0) > base_seq:
            res.ok = True
            res.message = f"跟着 {name} 的时候有人说话了，先停下来"
            return res
        meta = executor._meta()
        blocked = abort_reason(meta)
        if blocked:
            res.message = f"跟随被中止：{blocked}"
            res.needs_escalation = True
            res.escalation_reason = res.message
            return res
        sync.update(meta)
        target = sync.resolve_player(name)
        if not target:
            return _fail(res, f"{name} 下线了")
        tmap = str(target.get("map") or "")
        pos = target.get("pos") or []
        if not tmap or len(pos) < 2:
            time.sleep(0.5)
            continue
        if tmap != executor._map(meta):
            sub = ExecResult(mode="mp_follow")
            if not _travel_exact(executor, tmap, sub, progress):
                res.message = sub.message
                res.needs_escalation = True
                res.escalation_reason = f"跟随 {name} 跨图失败：{sub.message[:200]}"
                return res
            continue
        tile = (int(pos[0]), int(pos[1]))
        me = executor._pos(executor._meta())
        if abs(me[0] - tile[0]) + abs(me[1] - tile[1]) > 2:
            stand = executor._adjacent_stand(tmap, tile)
            if stand is not None:
                sub = ExecResult(mode="mp_follow")
                executor._walk_to(stand, sub, progress)
        time.sleep(0.4)
    res.ok = True
    res.message = f"跟了 {seconds} 秒（{name} 现在在 {target.get('map')} {target.get('pos')}）"
    return res


def mp_visit_house(executor, rest, world, house: str = "",
                   progress: Optional[ProgressFn] = None) -> ExecResult:
    res = ExecResult(mode="mp_visit_house", action="visit_house")
    blocked = _require_mp(res)
    if blocked:
        return blocked
    sync = get_mp_sync()
    target = sync.resolve_house(house)
    if target is None:
        return _fail(res, f"没有找到房子 {house or '（默认自己家）'}；可用：{_houses_brief(sync)}")
    map_name = str(target.get("map") or "").strip()
    if not map_name:
        return _fail(res, f"{_house_label(target)} 的室内还没加载（map 为空），等游戏把房子加载出来再试")
    label = _house_label(target)
    if progress:
        progress(f"去{label}（{map_name}）")
    if executor._map(executor._meta()) != map_name:
        if not _travel_exact(executor, map_name, res, progress):
            return _fail(res, res.message or f"进不了{label}（{map_name}）")
    res.ok = True
    me = executor._pos(executor._meta())
    res.message = f"进了{label}（{map_name}），位置 {me}。要用箱子/厨房/地窖可以继续具体动作"
    return res


def mp_rest_in_bed(executor, rest, world, house: str = "", seconds: Any = 60,
                   progress: Optional[ProgressFn] = None) -> ExecResult:
    res = ExecResult(mode="mp_rest_in_bed", action="rest_in_bed")
    blocked = _require_mp(res)
    if blocked:
        return blocked
    sync = get_mp_sync()
    target = sync.resolve_house(house)
    if target is None:
        return _fail(res, f"没有找到可以休息的房子 {house or ''}；可用：{_houses_brief(sync)}")
    map_name = str(target.get("map") or "").strip()
    if not map_name:
        return _fail(res, f"{_house_label(target)} 的室内还没加载，不能休息")
    if executor._map(executor._meta()) != map_name and not _travel_exact(executor, map_name, res, progress):
        return _fail(res, res.message or f"去{_house_label(target)}失败")
    seconds = _clamp(seconds, 10, 300, 60)
    return _run(executor, "mp_rest_in_bed", "rest_in_bed",
                {"house": map_name, "seconds": seconds}, timeout=float(seconds) + 120.0)


def mp_sleep(executor, rest, world, house: str = "", timeout: Any = 420,
             progress: Optional[ProgressFn] = None) -> ExecResult:
    res = ExecResult(mode="mp_sleep", action="sleep")
    blocked = _require_mp(res)
    if blocked:
        return blocked
    sync = get_mp_sync()
    target = sync.resolve_house(house)
    if target is None and sync.home_map:
        target = {"id": "home", "map": sync.home_map, "owner": "", "is_mine": True}
    map_name = str((target or {}).get("map") or "").strip()
    if not map_name:
        return _fail(res, "连自己家的室内名都拿不到，不能睡觉")
    if executor._map(executor._meta()) != map_name:
        if not _travel_exact(executor, map_name, res, progress):
            return _fail(res, res.message or f"回 {map_name} 睡觉失败")
    try:
        wait = float(timeout)
    except (TypeError, ValueError):
        wait = 420.0
    wait = max(300.0, min(600.0, wait))
    args: Dict[str, Any] = {"house": map_name}
    ack = executor._command("sleep", args, timeout=wait)
    res.steps += 1
    res.ok = bool(ack.get("ok"))
    res.message = str(ack.get("result") or ack.get("reason") or "")[:500]
    if not res.ok:
        res.needs_escalation = True
        res.escalation_reason = f"睡觉失败：{res.message[:260]}"
    return res


def mp_wait_chat(executor, seconds: Any = 60) -> ExecResult:
    res = ExecResult(mode="mp_wait_chat", action="wait_chat")
    blocked = _require_mp(res)
    if blocked:
        return blocked
    seconds = _clamp(seconds, 5, 300, 60)
    return _run(executor, "mp_wait_chat", "wait_chat", {"seconds": seconds}, timeout=float(seconds) + 60.0)


def mp_propose(executor, rest, world, player: str = "",
               progress: Optional[ProgressFn] = None) -> ExecResult:
    res = ExecResult(mode="mp_propose", action="propose")
    blocked = _require_mp(res)
    if blocked:
        return blocked
    sync = get_mp_sync()
    if not bool(getattr(sync.settings, "allow_propose", False)):
        return _fail(res, "配置里关闭了 AI 主动求婚（multiplayer.allow_propose=false）")
    target = sync.resolve_player(player)
    if not target:
        return _fail(res, "没有找到可以求婚的队友")
    name = str(target.get("name") or "")
    state = _meet_rounds(executor, name, 4, progress)
    if not state.get("ok"):
        return _fail(res, f"先走到 {name} 旁边失败：{state.get('reason')}")
    return _run(executor, "mp_propose", "propose", {"player": name}, timeout=180.0)


def mp_status() -> ExecResult:
    res = ExecResult(mode="mp_status", action="mp_status")
    blocked = _require_mp(res)
    if blocked:
        return blocked
    sync = get_mp_sync()
    players = "、".join(
        f"{p.get('name')}{'（主机）' if p.get('is_host') else ''}@{p.get('map')}{tuple(p.get('pos') or [])}"
        for p in sync.other_players()
    ) or "无"
    res.ok = True
    res.message = (f"联机模式={sync.mode}；你是{'主机' if sync.is_host else '客机'}；家={sync.home_map}；"
                   f"在线：{players}；房子：{_houses_brief(sync)}")
    return res


def run_mp_service(cap: str, params: Dict[str, Any], executor, rest, world,
                   progress: Optional[ProgressFn] = None) -> ExecResult:
    """services.run_service 的 mp_* 分支。"""
    params = dict(params or {})
    c = str(cap or "").strip()
    player = str(params.get("player") or params.get("name") or "")
    house = str(params.get("house") or params.get("home") or "")
    if c == "mp_say":
        return mp_say(executor, str(params.get("text") or ""))
    if c == "mp_set_mode":
        return mp_set_mode(executor, str(params.get("mode") or ""))
    if c == "mp_meet_player":
        return mp_meet_player(executor, rest, world, player, progress)
    if c == "mp_follow":
        return mp_follow(executor, rest, world, player, params.get("seconds"), progress)
    if c == "mp_visit_house":
        return mp_visit_house(executor, rest, world, house, progress)
    if c == "mp_rest_in_bed":
        return mp_rest_in_bed(executor, rest, world, house, params.get("seconds"), progress)
    if c == "mp_sleep":
        return mp_sleep(executor, rest, world, house, params.get("timeout"), progress)
    if c == "mp_wait_chat":
        return mp_wait_chat(executor, params.get("seconds"))
    if c == "mp_propose":
        return mp_propose(executor, rest, world, player, progress)
    if c == "mp_status":
        return mp_status()
    return _fail(ExecResult(mode=c), f"未知的联机能力：{c!r}")
