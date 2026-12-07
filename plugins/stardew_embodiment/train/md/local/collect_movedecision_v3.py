# -*- coding: utf-8 -*-
"""MoveDecision v3 专家轨迹采集器。

用真实地图环境 `RealMoveEnvV3` 跑 A* 专家，按场景写出 ≤4000 步的 `.npz` 分片：

    obs        (N,11,21,21) float16
    flags      (N,8)        float32
    actions    (N,)         int64
    is_critical(N,)         bool
    weight     (N,)         float32   (关键 2.5 / 普通 1.0)
    episode    (N,)         int32
    scenario   (N,)         S16
    map        (N,)         S32
    hardness   (N,)         S16       (额外元数据，训练分层用)
"""
from __future__ import annotations

import argparse
import json
import random
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import numpy as np

# 允许 `python train/collect_movedecision_v3.py` 与 `python collect_movedecision_v3.py`
_THIS_DIR = Path(__file__).resolve().parents[1] / "common"
if str(_THIS_DIR) not in sys.path:
    sys.path.insert(0, str(_THIS_DIR))

from real_env_2d_v3 import (  # noqa: E402
    SCENARIOS_V3,
    RealMapV3Pool,
    RealMoveEnvV3,
)

CRITICAL_WEIGHT = 2.5
NORMAL_WEIGHT = 1.0


@dataclass
class ScenarioStats:
    attempted: int = 0
    kept: int = 0
    success: int = 0
    discarded: int = 0
    steps: int = 0
    critical_steps: int = 0
    easy: int = 0
    medium: int = 0
    hard: int = 0
    portal_cells: int = 0
    maps: set = field(default_factory=set)


class ShardWriter:
    """把步数切到每片 ≤ max_steps 的 npz，避免一次性把所有 obs 放内存。"""

    def __init__(self, out_dir: Path, prefix: str, max_steps: int = 4000) -> None:
        self.out_dir = out_dir
        self.out_dir.mkdir(parents=True, exist_ok=True)
        self.prefix = prefix
        self.max_steps = int(max_steps)
        self.shard_index = 0
        self.files: List[str] = []
        self._buf: Dict[str, List[np.ndarray]] = {
            "obs": [],
            "flags": [],
            "actions": [],
            "is_critical": [],
            "weight": [],
            "episode": [],
            "scenario": [],
            "map": [],
            "hardness": [],
        }
        self.total_steps = 0

    @property
    def buffered(self) -> int:
        return int(sum(len(a) for a in self._buf["actions"]))

    def add_episode(
        self,
        obs: np.ndarray,
        flags: np.ndarray,
        actions: np.ndarray,
        critical: np.ndarray,
        weights: np.ndarray,
        episode_id: int,
        scenario: str,
        map_name: str,
        hardness: str,
    ) -> None:
        n = int(len(actions))
        if n <= 0:
            return
        # 先填满当前片，再把剩余步切成后续片
        offset = 0
        while offset < n:
            room = self.max_steps - self.buffered
            if room <= 0:
                self.flush()
                room = self.max_steps
            take = min(room, n - offset)
            sl = slice(offset, offset + take)
            self._buf["obs"].append(np.asarray(obs[sl], dtype=np.float16))
            self._buf["flags"].append(np.asarray(flags[sl], dtype=np.float32))
            self._buf["actions"].append(np.asarray(actions[sl], dtype=np.int64))
            self._buf["is_critical"].append(np.asarray(critical[sl], dtype=bool))
            self._buf["weight"].append(np.asarray(weights[sl], dtype=np.float32))
            self._buf["episode"].append(np.full(take, int(episode_id), dtype=np.int32))
            self._buf["scenario"].append(np.asarray([scenario] * take, dtype="S16"))
            self._buf["map"].append(np.asarray([map_name] * take, dtype="S32"))
            self._buf["hardness"].append(np.asarray([hardness] * take, dtype="S16"))
            offset += take
            self.total_steps += take
            if self.buffered >= self.max_steps:
                self.flush()

    def flush(self) -> None:
        if self.buffered <= 0:
            return
        arrays = {k: np.concatenate(v, axis=0) for k, v in self._buf.items() if v}
        name = f"{self.prefix}_{self.shard_index:05d}.npz"
        path = self.out_dir / name
        np.savez_compressed(path, **arrays)
        self.files.append(name)
        self.shard_index += 1
        self._buf = {k: [] for k in self._buf}
        print(f"  [shard] {name} steps={len(arrays['actions'])}")

    def close(self) -> None:
        self.flush()


def parse_scenarios(value: str) -> List[str]:
    value = (value or "all").strip()
    if value.lower() == "all":
        return list(SCENARIOS_V3)
    out: List[str] = []
    for item in value.replace(";", ",").split(","):
        item = item.strip()
        if not item:
            continue
        if item not in SCENARIOS_V3:
            raise ValueError(f"未知场景 {item!r}，可选: all,{','.join(SCENARIOS_V3)}")
        if item not in out:
            out.append(item)
    if not out:
        raise ValueError("--scenarios 为空")
    return out


def _rollout_expert(
    env: RealMoveEnvV3,
    scenario: str,
    seed: int,
    easy: bool = False,
    max_reset_tries: int = 8,
) -> Tuple[bool, Optional[Dict[str, np.ndarray]], Dict[str, Any], Optional[str]]:
    """跑 1 局专家；失败返回 None 轨迹。

    `easy=True` 时定向找短距离直线局（initial_path_len ≤ 6），
    用来补 Tier1 要求的 Easy 15% 供给——否则真实地图上 easy 只占 ~7%。
    """
    obs = None
    info: Dict[str, Any] = {}
    for attempt in range(max_reset_tries if easy else 1):
        obs, info = env.reset(scenario=scenario, seed=seed + attempt * 7919)
        dist = int(info.get("initial_path_len") or 0)
        if not easy or 0 < dist <= 6:
            break
    obs_list: List[np.ndarray] = []
    flags_list: List[np.ndarray] = []
    act_list: List[int] = []
    crit_list: List[bool] = []
    weight_list: List[float] = []
    done = False
    reason: Optional[str] = None
    steps = 0
    while not done and steps < 4000:
        action = env.expert_action()
        if action is None:
            reason = "expert_astar_unreachable"
            break
        obs_list.append(np.asarray(obs, dtype=np.float16))
        flags_list.append(np.asarray(env.flags, dtype=np.float32))
        act_list.append(int(action))
        # is_critical 由下一步的 info 给出（决策时状态）
        obs, _reward, terminated, truncated, info = env.step(int(action))
        crit = bool(info.get("is_critical", False))
        crit_list.append(crit)
        weight_list.append(CRITICAL_WEIGHT if crit else NORMAL_WEIGHT)
        done = bool(terminated or truncated)
        steps += 1

    if not env.success or not done:
        if reason is None:
            reason = str(info.get("failure_reason") or "not_success")
        return False, None, info, reason
    if not obs_list:
        return False, None, info, "empty_trajectory"
    return (
        True,
        {
            "obs": np.stack(obs_list, axis=0).astype(np.float16),
            "flags": np.stack(flags_list, axis=0).astype(np.float32),
            "actions": np.asarray(act_list, dtype=np.int64),
            "is_critical": np.asarray(crit_list, dtype=bool),
            "weight": np.asarray(weight_list, dtype=np.float32),
        },
        info,
        None,
    )


def collect(args: argparse.Namespace) -> Dict[str, Any]:
    scenarios = parse_scenarios(args.scenarios)
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    data_dir = Path(args.data) if args.data else (Path(__file__).resolve().parents[3] / "datasets" / "real_world")
    pool = RealMapV3Pool(data_dir)
    env = RealMoveEnvV3(pool, scenario=scenarios[0], max_steps=int(args.max_steps), seed=int(args.seed))

    writers = {s: ShardWriter(out_dir, s, max_steps=int(args.shard_size)) for s in scenarios}
    stats = {s: ScenarioStats() for s in scenarios}
    ep_counter = 0
    total_critical = 0
    total_steps = 0
    used_maps: set = set()

    print(
        f"[collect v3] maps={pool.map_count} scenarios={scenarios} "
        f"episodes_per_scenario={args.episodes_per_scenario} out={out_dir}",
        flush=True,
    )
    t0 = time.time()
    easy_ratio = float(getattr(args, "easy_ratio", 0.0) or 0.0)
    easy_rng = random.Random(int(args.seed) + 991)
    for si, scenario in enumerate(scenarios):
        st = stats[scenario]
        writer = writers[scenario]
        for ep in range(int(args.episodes_per_scenario)):
            seed = int(args.seed) + si * 100000 + ep
            st.attempted += 1
            want_easy = easy_ratio > 0 and easy_rng.random() < easy_ratio
            try:
                ok, traj, info, reason = _rollout_expert(env, scenario, seed, easy=want_easy)
            except Exception as exc:  # noqa: BLE001 - 单局异常不应中断整个采集
                st.discarded += 1
                if st.discarded <= 5:
                    print(f"  [{scenario}] ep={ep} exception: {type(exc).__name__}: {exc}", flush=True)
                continue
            if not ok or traj is None:
                st.discarded += 1
                if st.discarded <= 5:
                    print(f"  [{scenario}] ep={ep} discard reason={reason} map={info.get('map')}", flush=True)
                continue

            hardness = str(info.get("hardness") or "medium")
            episode_id = ep_counter
            ep_counter += 1
            st.kept += 1
            st.success += 1
            st.steps += len(traj["actions"])
            crit_n = int(traj["is_critical"].sum())
            st.critical_steps += crit_n
            st.portal_cells += int(info.get("portals") or 0)
            st.maps.add(str(info.get("map") or ""))
            used_maps.add(str(info.get("map") or ""))
            if hardness == "easy":
                st.easy += 1
            elif hardness == "hard":
                st.hard += 1
            else:
                st.medium += 1
            total_critical += crit_n
            total_steps += len(traj["actions"])
            writer.add_episode(
                traj["obs"],
                traj["flags"],
                traj["actions"],
                traj["is_critical"],
                traj["weight"],
                episode_id=episode_id,
                scenario=scenario,
                map_name=str(info.get("map") or ""),
                hardness=hardness,
            )
            if args.episodes_per_scenario <= 10 or (ep + 1) % 25 == 0:
                print(
                    f"  [{scenario}] {ep + 1}/{args.episodes_per_scenario} "
                    f"keep={st.kept} discard={st.discarded} steps={st.steps}",
                    flush=True,
                )

    for writer in writers.values():
        writer.close()

    # 汇总 manifest
    all_files: List[str] = []
    per_scenario: Dict[str, Any] = {}
    for scenario in scenarios:
        st = stats[scenario]
        files = writers[scenario].files
        all_files.extend(files)
        per_scenario[scenario] = {
            "episodes": int(st.kept),
            "attempted": int(st.attempted),
            "success": int(st.success),
            "discarded": int(st.discarded),
            "steps": int(st.steps),
            "critical_steps": int(st.critical_steps),
            "critical_ratio": round(st.critical_steps / max(1, st.steps), 4),
            "easy": int(st.easy),
            "medium": int(st.medium),
            "hard": int(st.hard),
            "portals": int(st.portal_cells),
            "maps": int(len(st.maps)),
            "map_names": sorted(st.maps),
            "files": files,
            "success_rate": round(st.success / max(1, st.attempted), 4),
        }

    # 真实地图去重计算 portal 总数
    unique_maps = {m for st in stats.values() for m in st.maps}
    portal_total = 0
    for name in unique_maps:
        mp = pool.by_name(name)
        if mp is not None:
            portal_total += len(mp.portals)

    manifest = {
        "version": 3,
        "format": "movedecision_v3",
        "seed": int(args.seed),
        "episodes_per_scenario": int(args.episodes_per_scenario),
        "scenarios_requested": scenarios,
        "scenarios": per_scenario,
        "total_episodes": int(sum(s.kept for s in stats.values())),
        "total_attempted": int(sum(s.attempted for s in stats.values())),
        "total_success": int(sum(s.success for s in stats.values())),
        "discarded": int(sum(s.discarded for s in stats.values())),
        "total_steps": int(total_steps),
        "straight_ratio_before": round(1.0 - total_critical / max(1, total_steps), 4),
        "critical_ratio_before": round(total_critical / max(1, total_steps), 4),
        "portals": int(portal_total),
        "portal_episode_total": int(sum(s.portal_cells for s in stats.values())),
        "map_count": int(len(unique_maps)),
        "map_pool_count": int(pool.map_count),
        "maps": sorted(unique_maps),
        "files": all_files,
        "shard_size": int(args.shard_size),
        "observation_shape": [11, 21, 21],
        "flag_dim": 8,
        "actions": 7,
        "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    (out_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    print("\n[collect v3] DONE", flush=True)
    for scenario in scenarios:
        s = per_scenario[scenario]
        print(
            f"  {scenario:30s} success={s['success_rate']:.3f} "
            f"episodes={s['episodes']} steps={s['steps']} "
            f"easy/med/hard={s['easy']}/{s['medium']}/{s['hard']} "
            f"discarded={s['discarded']} maps={s['maps']}",
            flush=True,
        )
    print(
        f"  total episodes={manifest['total_episodes']} steps={manifest['total_steps']} "
        f"straight_ratio_before={manifest['straight_ratio_before']:.3f} "
        f"maps={manifest['map_count']} portals={manifest['portals']} "
        f"elapsed={time.time() - t0:.1f}s",
        flush=True,
    )
    return manifest


def build_argparser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Collect MoveDecision v3 expert trajectories from real maps")
    p.add_argument("--episodes-per-scenario", type=int, default=400)
    p.add_argument("--scenarios", type=str, default="all")
    p.add_argument("--out", type=str, default="datasets/movedecision_v3")
    p.add_argument("--seed", type=int, default=2026)
    p.add_argument("--data", type=str, default="", help="real_world 根目录（默认插件 datasets/real_world）")
    p.add_argument("--shard-size", type=int, default=4000)
    p.add_argument("--max-steps", type=int, default=260)
    p.add_argument("--easy-ratio", type=float, default=0.0,
                   help="定向生成短距离直线局的比例（补 Tier1 要求的 Easy 15%%）")
    return p


def main(argv: Optional[Sequence[str]] = None) -> None:
    args = build_argparser().parse_args(argv)
    if args.episodes_per_scenario <= 0:
        raise SystemExit("--episodes-per-scenario 必须 > 0")
    if args.shard_size <= 0 or args.shard_size > 4000:
        raise SystemExit("--shard-size 必须在 (0, 4000]")
    collect(args)


if __name__ == "__main__":
    main()
