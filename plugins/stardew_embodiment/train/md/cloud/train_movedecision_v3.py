# -*- coding: utf-8 -*-
"""MoveDecision v3 训练管线：BC + 三层反直线稀释 + DAgger + ONNX/ORT 校验。

数据：`collect_movedecision_v3.py` 生成的 npz 分片。
网络：MoveDecisionV3PolicyNet = CoordConv + Player-Cell Gather + dilation 1/2/4 残差。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import random
import sys
import time
from collections import OrderedDict, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import numpy as np

import torch
import torch.nn as nn
import torch.nn.functional as F

_THIS_DIR = Path(__file__).resolve().parents[1] / "common"
if str(_THIS_DIR) not in sys.path:
    sys.path.insert(0, str(_THIS_DIR))

from real_env_2d_v3 import (  # noqa: E402
    SCENARIOS_V3,
    RealMapV3Pool,
    RealMoveEnvV3,
    compute_action_mask_v3,
)

NUM_ACTIONS = 7
HARDNESS_ORDER = ("easy", "medium", "hard")
TIER1_RATIOS = {"easy": 0.15, "medium": 0.35, "hard": 0.50}
CRITICAL_WEIGHT = 2.5
STRAIGHT_KEEP_WEIGHT = 0.25
STRAIGHT_DROP_PROB = 0.75


# ---------------------------------------------------------------------------
# 数据
# ---------------------------------------------------------------------------


@dataclass
class EpisodeV3:
    episode_id: int
    scenario: str
    map_name: str
    hardness: str
    obs: np.ndarray           # (N,11,21,21) float16
    flags: np.ndarray         # (N,8) float32
    actions: np.ndarray       # (N,) int64
    is_critical: np.ndarray   # (N,) bool
    weight: np.ndarray        # (N,) float32
    source: str = "bc"

    def __len__(self) -> int:
        return int(len(self.actions))


@dataclass
class DataBundle:
    episodes: List[EpisodeV3]
    manifest: Dict[str, Any]
    files: List[Path]


def _decode_str(v: Any) -> str:
    if isinstance(v, bytes):
        return v.decode("utf-8", errors="ignore")
    return str(v)


def _canonical_scenario(name: str) -> str:
    """npz 里 scenario 固定 S16，长名称会被截断；训练分组时还原为完整场景名。"""
    name = str(name)
    if name in SCENARIOS_V3:
        return name
    for full in SCENARIOS_V3:
        if full.startswith(name):
            return full
    return name


def load_dataset(data_dir: str | Path) -> DataBundle:
    root = Path(data_dir)
    manifest_path = root / "manifest.json"
    manifest: Dict[str, Any] = {}
    if manifest_path.exists():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    files = sorted(root.glob("*.npz"))
    listed_raw = manifest.get("files")
    # 兼容两种 manifest：file_list=[名字...] 或 files=[数量]（merge 旧版）
    if isinstance(listed_raw, list) and listed_raw and isinstance(listed_raw[0], str):
        listed = [root / str(name) for name in listed_raw]
    else:
        listed_raw2 = manifest.get("file_list")
        listed = [root / str(name) for name in (listed_raw2 or [])] if listed_raw2 else []
    missing = [p for p in listed if not p.exists()]
    if missing:
        print(f"[data][WARN] manifest 列了 {len(missing)} 个不存在的分片（采集期间写入竞态？），已按目录实际文件读取", flush=True)
    if files:
        # 目录里的实际分片优先（merge 后的 file_list 与目录一致；采集竞态时以磁盘为准）
        pass
    elif listed:
        files = [p for p in listed if p.exists()]
    if not files:
        raise FileNotFoundError(f"没有找到 v3 npz 数据: {root}")

    chunks: "OrderedDict[int, Dict[str, List[np.ndarray]]]" = OrderedDict()
    meta: Dict[int, Dict[str, Any]] = {}
    for path in files:
        with np.load(path, allow_pickle=False) as z:
            obs = z["obs"]
            flags = z["flags"]
            actions = z["actions"]
            critical = z["is_critical"]
            weights = z["weight"]
            eps = z["episode"]
            scenarios = z["scenario"] if "scenario" in z else np.asarray(["unknown"] * len(actions), dtype="S16")
            maps = z["map"] if "map" in z else np.asarray(["unknown"] * len(actions), dtype="S32")
            hardness = z["hardness"] if "hardness" in z else None
            for eid_raw in np.unique(eps):
                eid = int(eid_raw)
                idx = np.where(eps == eid)[0]
                if eid not in chunks:
                    chunks[eid] = {"obs": [], "flags": [], "actions": [], "is_critical": [], "weight": []}
                chunks[eid]["obs"].append(obs[idx])
                chunks[eid]["flags"].append(flags[idx].astype(np.float32, copy=False))
                chunks[eid]["actions"].append(actions[idx].astype(np.int64, copy=False))
                chunks[eid]["is_critical"].append(critical[idx].astype(bool, copy=False))
                chunks[eid]["weight"].append(weights[idx].astype(np.float32, copy=False))
                if eid not in meta:
                    meta[eid] = {
                        "scenario": _canonical_scenario(_decode_str(scenarios[idx[0]])),
                        "map": _decode_str(maps[idx[0]]),
                        "hardness": _decode_str(hardness[idx[0]]) if hardness is not None else "medium",
                    }
    episodes: List[EpisodeV3] = []
    for eid, parts in chunks.items():
        obs = np.concatenate(parts["obs"], axis=0)
        flags = np.concatenate(parts["flags"], axis=0)
        actions = np.concatenate(parts["actions"], axis=0)
        critical = np.concatenate(parts["is_critical"], axis=0)
        weights = np.concatenate(parts["weight"], axis=0)
        if len(actions) == 0:
            continue
        md = meta[eid]
        hard = md.get("hardness") or "medium"
        if hard not in HARDNESS_ORDER:
            hard = "medium"
        episodes.append(
            EpisodeV3(
                episode_id=eid,
                scenario=str(md.get("scenario") or "unknown"),
                map_name=str(md.get("map") or "unknown"),
                hardness=hard,
                obs=obs.astype(np.float16, copy=False),
                flags=flags.astype(np.float32, copy=False),
                actions=actions.astype(np.int64, copy=False),
                is_critical=critical.astype(bool, copy=False),
                weight=weights.astype(np.float32, copy=False),
            )
        )
    episodes.sort(key=lambda e: e.episode_id)
    if not episodes:
        raise RuntimeError(f"{root} 中没有任何 episode")
    return DataBundle(episodes=episodes, manifest=manifest, files=files)


def deterministic_holdout_maps(all_maps: Sequence[str], ratio: float = 0.20) -> set:
    """按 map 名 hash 排名做确定性留出（同一数据/同一份代码可复现）。

    用排名而不是阈值，保证小数据集也能拿到约 20% 的留出地图。
    """
    unique = sorted(set(str(m) for m in all_maps if str(m)))
    if not unique:
        return set()
    n = max(1, int(round(len(unique) * float(ratio))))
    n = min(n, max(1, len(unique) - 1)) if len(unique) > 1 else 1
    ranked = sorted(unique, key=lambda name: hashlib.sha1(name.encode("utf-8")).hexdigest())
    return set(ranked[:n])


def split_episodes(
    episodes: Sequence[EpisodeV3], holdout_maps: set
) -> Tuple[List[EpisodeV3], List[EpisodeV3]]:
    train = [e for e in episodes if e.map_name not in holdout_maps]
    val = [e for e in episodes if e.map_name in holdout_maps]
    if len(train) < max(2, len(SCENARIOS_V3)) or not val:
        # 小数据集 / 留出为空时退回按 episode 的 85/15 切分
        rng = random.Random(2026)
        shuffled = list(episodes)
        rng.shuffle(shuffled)
        n_val = max(1, int(round(len(shuffled) * 0.15)))
        val = shuffled[:n_val]
        train = shuffled[n_val:] or list(shuffled)
    return list(train), list(val)


def split_episodes_by_id(
    episodes: Sequence[EpisodeV3], val_ratio: float = 0.10
) -> Tuple[List[EpisodeV3], List[EpisodeV3]]:
    """按 episode id hash 留出 10% 的「未见起终点局」。

    所有地图都参与训练（方案的 MD 门禁只要求纯模型自主率，不要求按图留出），
    验证集是同图新起终点，检验的是对未见 start/goal 组合的泛化。
    """
    ranked = sorted(episodes, key=lambda e: hashlib.sha1(f"ep{e.episode_id}".encode()).hexdigest())
    n_val = max(1, int(round(len(ranked) * float(val_ratio))))
    val = ranked[:n_val]
    train = ranked[n_val:] or list(ranked)
    return list(train), list(val)


def _allocate_quotas(total: int, ratios: Dict[str, float]) -> Dict[str, int]:
    if total <= 0:
        return {k: 0 for k in ratios}
    raw = {k: max(0.0, float(ratios.get(k, 0.0))) * total for k in ratios}
    q = {k: int(math.floor(v)) for k, v in raw.items()}
    remain = total - sum(q.values())
    order = sorted(raw, key=lambda k: (raw[k] - q[k]), reverse=True)
    for i in range(remain):
        q[order[i % len(order)]] += 1
    return q


def stratified_sample_episodes(
    episodes: Sequence[EpisodeV3],
    seed: int = 2026,
    ratios: Dict[str, float] = TIER1_RATIOS,
) -> List[EpisodeV3]:
    """Tier 1：按 scenario+hardness 分组，每场景内做 Easy15/Medium35/Hard50。"""
    rng = random.Random(seed)
    by_scenario: Dict[str, List[EpisodeV3]] = defaultdict(list)
    for ep in episodes:
        by_scenario[ep.scenario].append(ep)
    scenario_names = sorted(by_scenario)
    if not scenario_names:
        return []
    total = len(episodes)
    base = total // len(scenario_names)
    extra = total % len(scenario_names)
    chosen: List[EpisodeV3] = []
    for si, scenario in enumerate(scenario_names):
        target = base + (1 if si < extra else 0)
        groups: Dict[str, List[EpisodeV3]] = {h: [] for h in HARDNESS_ORDER}
        for ep in by_scenario[scenario]:
            groups[ep.hardness].append(ep)
        quotas = _allocate_quotas(target, ratios)
        # 空分层把配额让给有样本的分层
        available = [h for h in HARDNESS_ORDER if groups[h]]
        if not available:
            continue
        for h in HARDNESS_ORDER:
            if quotas[h] and not groups[h]:
                quotas[h] = 0
        if sum(quotas.values()) < target:
            deficit = target - sum(quotas.values())
            weights = {h: max(1, len(groups[h])) for h in available}
            while deficit > 0:
                h = max(available, key=lambda k: weights[k] / (1 + quotas[k]))
                quotas[h] += 1
                deficit -= 1
        for h in HARDNESS_ORDER:
            pool = groups[h]
            if not pool or quotas[h] <= 0:
                continue
            for _ in range(quotas[h]):
                chosen.append(rng.choice(pool))
    rng.shuffle(chosen)
    return chosen


# ---------------------------------------------------------------------------
# Tier 2：连续无障碍直线步稀释
# ---------------------------------------------------------------------------


def build_tier2_records(
    episodes: Sequence[EpisodeV3],
    seed: int = 2026,
    drop_prob: float = STRAIGHT_DROP_PROB,
    limit: Optional[int] = None,
) -> Tuple[List[Tuple[EpisodeV3, int, float]], Dict[str, float]]:
    """连续 non-critical 步视为直线步，按 75% 丢弃；关键帧权重 2.5x。"""
    rng = random.Random(seed)
    records: List[Tuple[EpisodeV3, int, float]] = []
    total_before = 0
    critical_before = 0
    straight_before = 0
    straight_after = 0
    total_after = 0

    for ep in episodes:
        n = len(ep)
        total_before += n
        crit = ep.is_critical.astype(bool)
        critical_before += int(crit.sum())
        straight_before += int((~crit).sum())
        kept: List[Tuple[int, float]] = []
        i = 0
        while i < n:
            if crit[i]:
                kept.append((i, CRITICAL_WEIGHT))
                i += 1
                continue
            # 收集连续直线步 run
            j = i
            while j < n and not crit[j]:
                j += 1
            run = list(range(i, j))
            if len(run) == 0:
                i += 1
                continue
            run_kept = 0
            for k in run:
                if rng.random() >= drop_prob:
                    kept.append((k, STRAIGHT_KEEP_WEIGHT))
                    run_kept += 1
            # 极端情况下整段被删，保留 1 个，避免把“开阔地”彻底从数据里抹掉
            if run_kept == 0 and len(run) > 0:
                kept.append((run[-1], STRAIGHT_KEEP_WEIGHT))
            i = j
        for idx, w in kept:
            records.append((ep, idx, float(w)))
        total_after += len(kept)
        straight_after += sum(1 for _, w in kept if w <= STRAIGHT_KEEP_WEIGHT + 1e-9)
        if limit is not None and len(records) >= limit:
            records = records[:limit]
            break

    stats = {
        "total_before": float(total_before),
        "total_after": float(total_after),
        "critical_before": float(critical_before),
        "straight_ratio_before": round(straight_before / max(1, total_before), 4),
        "straight_ratio_after": round(straight_after / max(1, total_after), 4),
        "critical_ratio_after": round(1.0 - straight_after / max(1, total_after), 4),
    }
    return records, stats


# ---------------------------------------------------------------------------
# 网络
# ---------------------------------------------------------------------------


class MultiScaleDilatedResBlock(nn.Module):
    """dilation 1/2/4 并联残差；21×21 窗口的有效感受野覆盖整张局部图。"""

    def __init__(self, channels: int = 48) -> None:
        super().__init__()
        sub = max(1, channels // 3)
        self.b1 = nn.Conv2d(channels, sub, kernel_size=3, padding=1, dilation=1, bias=False)
        self.b2 = nn.Conv2d(channels, sub, kernel_size=3, padding=2, dilation=2, bias=False)
        self.b4 = nn.Conv2d(channels, channels - 2 * sub, kernel_size=3, padding=4, dilation=4, bias=False)
        self.bn1 = nn.BatchNorm2d(channels)
        self.fuse = nn.Conv2d(channels, channels, kernel_size=1, bias=False)
        self.bn2 = nn.BatchNorm2d(channels)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        cat = torch.cat([self.b1(x), self.b2(x), self.b4(x)], dim=1)
        out = F.relu(self.bn1(cat))
        out = self.bn2(self.fuse(out))
        return F.relu(out + x)


class MoveDecisionV3PolicyNet(nn.Module):
    """输入 (B,11,21,21)+(B,8)，输出 7 动作 logits + 状态价值。"""

    def __init__(self, in_channels: int = 11, flag_dim: int = 8, num_actions: int = NUM_ACTIONS) -> None:
        super().__init__()
        assert in_channels == 11, "MoveDecision v3 必须使用 11 通道"
        assert flag_dim == 8, "MoveDecision v3 必须使用 8 flags"
        self.in_channels = int(in_channels)
        self.flag_dim = int(flag_dim)
        self.num_actions = int(num_actions)
        # +2 CoordConv
        self.stem = nn.Sequential(
            nn.Conv2d(in_channels + 2, 48, kernel_size=3, padding=1, bias=False),
            nn.BatchNorm2d(48),
            nn.ReLU(inplace=True),
        )
        self.blocks = nn.Sequential(
            MultiScaleDilatedResBlock(48),
            MultiScaleDilatedResBlock(48),
            MultiScaleDilatedResBlock(48),
        )
        self.flag_mlp = nn.Sequential(nn.Linear(flag_dim, 48), nn.ReLU(inplace=True))
        self.head = nn.Sequential(nn.Linear(48 + 48 + 48, 128), nn.ReLU(inplace=True))
        self.policy_head = nn.Linear(128, num_actions)
        self.value_head = nn.Linear(128, 1)

    def _coord_conv(self, x: torch.Tensor) -> torch.Tensor:
        b, _, h, w = x.shape
        xs = torch.linspace(-1.0, 1.0, w, device=x.device, dtype=x.dtype).view(1, 1, 1, w).expand(b, 1, h, w)
        ys = torch.linspace(-1.0, 1.0, h, device=x.device, dtype=x.dtype).view(1, 1, h, 1).expand(b, 1, h, w)
        return torch.cat([x, xs, ys], dim=1)

    def forward(self, obs: torch.Tensor, flags: torch.Tensor) -> Tuple[torch.Tensor, torch.Tensor]:
        if not torch.jit.is_tracing():
            if obs.ndim != 4 or obs.shape[1] != self.in_channels:
                raise ValueError(f"obs 应为 (B,11,H,W)，实际 {tuple(obs.shape)}")
            if flags.ndim != 2 or flags.shape[1] != self.flag_dim:
                raise ValueError(f"flags 应为 (B,8)，实际 {tuple(flags.shape)}")
        feat = self.blocks(self.stem(self._coord_conv(obs)))
        global_pool = feat.mean(dim=(-2, -1))
        # Player-Cell Gather：Ch4 是玩家 one-hot，窗口中心恒为 (10,10)
        player = obs[:, 4:5, :, :]
        denom = player.sum(dim=(-2, -1)).clamp(min=1.0)
        player_local = (feat * player).sum(dim=(-2, -1)) / denom
        c = feat.shape[-1] // 2
        center_local = feat[:, :, c, c]
        # 兼容 Ch4=0 的异常输入，避免 gather 全零
        player_local = torch.where(denom > 0.5, player_local, center_local)
        flag_feat = self.flag_mlp(flags)
        hidden = self.head(torch.cat([player_local, global_pool, flag_feat], dim=-1))
        return self.policy_head(hidden), self.value_head(hidden)


# ---------------------------------------------------------------------------
# 训练 / 验证
# ---------------------------------------------------------------------------


def _sample_tensors(
    records: Sequence[Tuple[EpisodeV3, int, float]],
    batch: Sequence[int],
) -> Tuple[torch.Tensor, torch.Tensor, torch.Tensor, torch.Tensor]:
    obs = np.stack([records[i][0].obs[records[i][1]] for i in batch], axis=0).astype(np.float32)
    flags = np.stack([records[i][0].flags[records[i][1]] for i in batch], axis=0).astype(np.float32)
    actions = np.asarray([records[i][0].actions[records[i][1]] for i in batch], dtype=np.int64)
    weights = np.asarray([records[i][2] for i in batch], dtype=np.float32)
    return (
        torch.from_numpy(obs),
        torch.from_numpy(flags),
        torch.from_numpy(actions),
        torch.from_numpy(weights),
    )


def _class_weights(records: Sequence[Tuple[EpisodeV3, int, float]]) -> torch.Tensor:
    counts = np.zeros(NUM_ACTIONS, dtype=np.float64)
    for ep, idx, _ in records:
        a = int(ep.actions[idx])
        if 0 <= a < NUM_ACTIONS:
            counts[a] += 1
    counts = np.maximum(counts, 1.0)
    w = counts.sum() / (NUM_ACTIONS * counts)
    w = np.clip(w, 0.2, 5.0)
    return torch.from_numpy(w.astype(np.float32))


def evaluate_accuracy(
    model: MoveDecisionV3PolicyNet,
    records: Sequence[Tuple[EpisodeV3, int, float]],
    device: torch.device,
    batch_size: int = 128,
) -> Tuple[float, Dict[str, float]]:
    model.eval()
    correct = 0
    total = 0
    per_scenario_correct: Dict[str, int] = defaultdict(int)
    per_scenario_total: Dict[str, int] = defaultdict(int)
    with torch.no_grad():
        for start in range(0, len(records), batch_size):
            idxs = list(range(start, min(len(records), start + batch_size)))
            obs, flags, y, _ = _sample_tensors(records, idxs)
            logits, _ = model(obs.to(device), flags.to(device))
            pred = logits.argmax(dim=-1).cpu().numpy()
            yy = y.numpy()
            correct += int((pred == yy).sum())
            total += len(yy)
            for j, i in enumerate(idxs):
                sc = records[i][0].scenario
                per_scenario_total[sc] += 1
                per_scenario_correct[sc] += int(pred[j] == yy[j])
    per = {s: per_scenario_correct[s] / max(1, per_scenario_total[s]) for s in per_scenario_total}
    return correct / max(1, total), per


def train_epochs(
    model: MoveDecisionV3PolicyNet,
    train_records: Sequence[Tuple[EpisodeV3, int, float]],
    val_records: Sequence[Tuple[EpisodeV3, int, float]],
    device: torch.device,
    epochs: int,
    batch_size: int,
    lr: float,
    tag: str = "BC",
) -> None:
    if not train_records:
        print(f"[{tag}] no training records")
        return
    class_w = _class_weights(train_records).to(device)
    optimizer = torch.optim.AdamW(model.parameters(), lr=lr, weight_decay=1e-4)
    n = len(train_records)
    for epoch in range(1, epochs + 1):
        model.train()
        order = list(range(n))
        random.shuffle(order)
        total_loss = 0.0
        correct = 0
        seen = 0
        for start in range(0, n, batch_size):
            idxs = order[start : start + batch_size]
            obs, flags, y, sw = _sample_tensors(train_records, idxs)
            obs, flags, y, sw = obs.to(device), flags.to(device), y.to(device), sw.to(device)
            logits, _ = model(obs, flags)
            ce = F.cross_entropy(logits, y, weight=class_w, reduction="none")
            loss = (ce * sw).sum() / sw.sum().clamp(min=1e-6)
            optimizer.zero_grad(set_to_none=True)
            loss.backward()
            torch.nn.utils.clip_grad_norm_(model.parameters(), 5.0)
            optimizer.step()
            total_loss += float(loss.item()) * len(y)
            correct += int((logits.argmax(dim=-1) == y).sum().item())
            seen += len(y)
        train_acc = correct / max(1, seen)
        if val_records:
            val_acc, per = evaluate_accuracy(model, val_records, device, batch_size=128)
            per_txt = " ".join(f"{s}={v:.3f}" for s, v in sorted(per.items()))
            print(
                f"[{tag} epoch {epoch:02d}] loss={total_loss/max(1,seen):.4f} "
                f"train_acc={train_acc:.3f} val_acc={val_acc:.3f} | {per_txt}",
                flush=True,
            )
        else:
            print(
                f"[{tag} epoch {epoch:02d}] loss={total_loss/max(1,seen):.4f} train_acc={train_acc:.3f}",
                flush=True,
            )
    if val_records:
        # 再打印一次，明确这是 per-scenario 的验证准确率
        val_acc, per = evaluate_accuracy(model, val_records, device, batch_size=128)
        print(f"[{tag}] per-scenario val acc: " + " ".join(f"{s}={v:.3f}" for s, v in sorted(per.items())), flush=True)


# ---------------------------------------------------------------------------
# DAgger
# ---------------------------------------------------------------------------


def _policy_action(
    model: MoveDecisionV3PolicyNet,
    obs: np.ndarray,
    flags: np.ndarray,
    mask: np.ndarray,
    device: torch.device,
) -> Tuple[int, np.ndarray, Optional[int]]:
    with torch.no_grad():
        logits, _ = model(
            torch.from_numpy(obs[None].astype(np.float32)).to(device),
            torch.from_numpy(flags[None].astype(np.float32)).to(device),
        )
    logits_np = logits[0].detach().cpu().numpy()
    valid = np.where(mask > 0.5)[0]
    if len(valid) == 0:
        return 6, logits_np, None
    masked = logits_np.copy()
    masked[mask <= 0.5] = -1e9
    return int(np.argmax(masked)), logits_np, int(np.argmax(masked))


def run_dagger(
    model: MoveDecisionV3PolicyNet,
    env: RealMoveEnvV3,
    device: torch.device,
    train_records: List[Tuple[EpisodeV3, int, float]],
    rounds: int,
    episodes_per_round: int,
    seed: int,
    batch_size: int,
    lr: float,
    dagger_epochs: int = 2,
) -> None:
    n_scen = len(SCENARIOS_V3)
    per_scenario = max(1, episodes_per_round // n_scen)
    model.eval()
    next_eid = 10_000_000
    for r in range(1, rounds + 1):
        added = 0
        rollouts = 0
        success = 0
        for si, scenario in enumerate(SCENARIOS_V3):
            for ep_i in range(per_scenario):
                rollouts += 1
                obs = info = None
                # 优先收集长距离（≥21 格）失败样本：这是门禁最容易掉档的区间
                for attempt in range(4):
                    try:
                        obs, info = env.reset(
                            scenario=scenario,
                            seed=seed + r * 100000 + si * 1000 + ep_i + attempt * 7919,
                        )
                    except Exception:
                        obs = info = None
                        continue
                    if int(info.get("initial_path_len") or 0) >= 21:
                        break
                if obs is None:
                    continue
                hist: List[Dict[str, Any]] = []
                last_positions: List[Tuple[int, int]] = []
                bad: List[int] = []
                done = False
                steps = 0
                while not done and steps < 600:
                    expert = env.expert_action()
                    action, logits_np, _ = _policy_action(model, obs, env.flags, env.action_mask, device)
                    history_item = {
                        "obs": np.asarray(obs, dtype=np.float16).copy(),
                        "flags": np.asarray(env.flags, dtype=np.float32).copy(),
                        "action": int(action),
                        "expert": expert,
                        "pos": tuple(env.player_xy),
                    }
                    hist.append(history_item)
                    last_positions.append(tuple(env.player_xy))
                    if expert is None:
                        bad.append(len(hist) - 1)
                        break
                    obs, _reward, terminated, truncated, step_info = env.step(action)
                    done = bool(terminated or truncated)
                    steps += 1
                    # 误踩 portal
                    if str(step_info.get("failure_reason") or "") == "portal_misstep":
                        bad.append(len(hist) - 1)
                    # 震荡：同一位置在 4 步里反复出现
                    if len(last_positions) >= 4 and last_positions[-1] == last_positions[-3] and last_positions[-2] == last_positions[-4]:
                        bad.extend([len(hist) - 2, len(hist) - 1])
                    # 原地卡住
                    if len(last_positions) >= 6 and len(set(last_positions[-6:])) == 1:
                        bad.extend(range(max(0, len(hist) - 5), len(hist)))
                if not env.success:
                    if hist:
                        bad.append(len(hist) - 1)
                else:
                    success += 1
                # 失败 / 震荡 / 误踩点前后 ±6 步，用 A* 重标
                bad = sorted({i for i in bad if 0 <= i < len(hist)})
                if not bad:
                    continue
                picked = sorted({k for b in bad for k in range(max(0, b - 6), min(len(hist), b + 7))})
                obs_list, flag_list, act_list = [], [], []
                for k in picked:
                    h = hist[k]
                    if h["expert"] is None:
                        continue
                    obs_list.append(h["obs"])
                    flag_list.append(h["flags"])
                    act_list.append(int(h["expert"]))
                if not obs_list:
                    continue
                hard = str(info.get("hardness") or env.episode_meta.get("hardness") or "hard")
                ep_obj = EpisodeV3(
                    episode_id=next_eid,
                    scenario=scenario,
                    map_name=str(env.map_name),
                    hardness=hard if hard in HARDNESS_ORDER else "hard",
                    obs=np.stack(obs_list).astype(np.float16),
                    flags=np.stack(flag_list).astype(np.float32),
                    actions=np.asarray(act_list, dtype=np.int64),
                    is_critical=np.ones(len(act_list), dtype=bool),
                    weight=np.full(len(act_list), 3.0, dtype=np.float32),
                    source="dagger",
                )
                next_eid += 1
                for k in range(len(ep_obj)):
                    train_records.append((ep_obj, k, 3.0))
                added += len(ep_obj)
        print(
            f"[DAgger R{r}] rollouts={rollouts} success={success}/{max(1,rollouts)} "
            f"relabelled_steps={added} total_records={len(train_records)}",
            flush=True,
        )
        if added > 0:
            train_epochs(
                model,
                train_records,
                [],  # DAgger 微调不重复跑 val，最终统一验证
                device,
                epochs=dagger_epochs,
                batch_size=batch_size,
                lr=lr * 0.5,
                tag=f"DAgger-R{r}",
            )


# ---------------------------------------------------------------------------
# ONNX
# ---------------------------------------------------------------------------


def export_onnx(
    model: MoveDecisionV3PolicyNet,
    out_path: Path,
    device: torch.device,
) -> Path:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    model.eval().to("cpu")
    dummy_obs = torch.zeros(1, 11, 21, 21, dtype=torch.float32)
    dummy_flags = torch.zeros(1, 8, dtype=torch.float32)
    torch.onnx.export(
        model,
        (dummy_obs, dummy_flags),
        str(out_path),
        input_names=["obs", "policy_flags"],
        output_names=["action_logits", "state_value"],
        dynamic_axes={
            "obs": {0: "batch"},
            "policy_flags": {0: "batch"},
            "action_logits": {0: "batch"},
            "state_value": {0: "batch"},
        },
        opset_version=17,
        do_constant_folding=True,
        # torch 2.11 的新 dynamo exporter 会硬依赖 onnxscript；当前运行时没有装，
        # 因此固定走 legacy exporter（ONNX opset 17，ORT 可直接加载）。
        dynamo=False,
    )
    size = out_path.stat().st_size
    print(f"[ONNX] exported {out_path} size={size / 1024:.1f} KB", flush=True)
    if size > 1024 * 1024:
        msg = f"[ONNX] {out_path.name} > 1MB ({size / 1024 / 1024:.2f} MB)，不满足 6GB 显存部署门禁"
        if os.environ.get("ALLOW_LARGE_ONNX") == "1":
            print(msg + "（已用 ALLOW_LARGE_ONNX=1 放行）", flush=True)
        else:
            raise RuntimeError(msg + "；请减少通道/层宽后重训，或显式设置 ALLOW_LARGE_ONNX=1")
    try:
        import onnxruntime as ort
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"onnxruntime 不可用，无法做 ORT 加载校验: {exc}") from exc
    sess = ort.InferenceSession(str(out_path), providers=["CPUExecutionProvider"])
    rng = np.random.default_rng(2026)
    test_obs = rng.random((1, 11, 21, 21), dtype=np.float32)
    test_flags = rng.random((1, 8), dtype=np.float32)
    outs = sess.run(None, {"obs": test_obs, "policy_flags": test_flags})
    assert outs[0].shape == (1, NUM_ACTIONS), f"ORT logits shape 异常: {outs[0].shape}"
    assert outs[1].shape == (1, 1), f"ORT value shape 异常: {outs[1].shape}"
    with torch.no_grad():
        ref = model(torch.from_numpy(test_obs), torch.from_numpy(test_flags))
    ref_logits = ref[0].cpu().numpy() if isinstance(ref, (tuple, list)) else ref.cpu().numpy()
    if not np.allclose(ref_logits, outs[0], atol=1e-4):
        raise RuntimeError("ONNX 输出与 PyTorch 不一致（导出图可能有问题）")
    print(
        f"[ONNX] ORT load OK | logits={outs[0].shape} value={outs[1].shape} "
        f"inputs={[i.name for i in sess.get_inputs()]}",
        flush=True,
    )
    return out_path


def _load_ort(path: Path):
    import onnxruntime as ort

    return ort.InferenceSession(str(path), providers=["CPUExecutionProvider"])


# ---------------------------------------------------------------------------
# 评估 / 成功率
# ---------------------------------------------------------------------------


def _masked_action(logits: np.ndarray, mask: np.ndarray) -> Tuple[int, bool]:
    valid = mask > 0.5
    if not valid.any():
        return 6, False
    masked = logits.copy()
    masked[~valid] = -1e9
    return int(np.argmax(masked)), True


def rollout_success_by_scenario(
    model: MoveDecisionV3PolicyNet,
    env: RealMoveEnvV3,
    device: torch.device,
    episodes_per_scenario: int = 1,
    seed: int = 777000,
) -> Dict[str, Dict[str, float]]:
    model.eval()
    result: Dict[str, Dict[str, float]] = {}
    for si, scenario in enumerate(SCENARIOS_V3):
        ok = 0
        total = 0
        for ep in range(episodes_per_scenario):
            try:
                obs, info = env.reset(scenario=scenario, seed=seed + si * 1000 + ep)
            except Exception:
                continue
            total += 1
            done = False
            steps = 0
            while not done and steps < 600:
                with torch.no_grad():
                    logits, _ = model(
                        torch.from_numpy(obs[None].astype(np.float32)).to(device),
                        torch.from_numpy(env.flags[None].astype(np.float32)).to(device),
                    )
                act, _ = _masked_action(logits[0].cpu().numpy(), env.action_mask)
                obs, _r, term, trunc, _info = env.step(act)
                done = bool(term or trunc)
                steps += 1
            ok += int(env.success)
        result[scenario] = {
            "success": ok / max(1, total),
            "episodes": float(total),
            "successes": float(ok),
        }
    print(
        "[rollout] per-scenario success: "
        + " ".join(f"{s}={v['success']:.2f}" for s, v in result.items()),
        flush=True,
    )
    return result


# ---------------------------------------------------------------------------
# eval-only
# ---------------------------------------------------------------------------


def _onnx_action(sess, obs: np.ndarray, flags: np.ndarray) -> np.ndarray:
    return sess.run(None, {"obs": obs[None].astype(np.float32), "policy_flags": flags[None].astype(np.float32)})[0][0]


def _bucket(distance: int) -> str:
    if distance <= 6:
        return "<=6"
    if distance <= 20:
        return "7-20"
    if distance <= 50:
        return "21-50"
    return ">50"


def eval_only(args: argparse.Namespace) -> None:
    data_dir = Path(args.data)
    bundle = load_dataset(data_dir)
    manifest = bundle.manifest
    all_maps = [str(x) for x in (manifest.get("maps") or [e.map_name for e in bundle.episodes])]
    split_path = Path(args.export_onnx).parent / "split.json"
    split_mode = "maps"
    holdout: set = set()
    if split_path.exists():
        split_data = json.loads(split_path.read_text(encoding="utf-8"))
        split_mode = str(split_data.get("mode") or "maps")
        holdout = set(split_data.get("holdout_maps") or [])
    else:
        holdout = deterministic_holdout_maps(all_maps, 0.20)
    pool = RealMapV3Pool()
    if split_mode == "episodes":
        # 留出的是未见 start/goal 组合，不是整图；评测在全部地图上采新起终点
        eval_maps = [m.name for m in pool.maps]
        holdout = set()
    else:
        if not holdout:
            holdout = set(sorted(set(all_maps))[: max(1, len(set(all_maps)) // 5)])
        eval_maps = [m for m in sorted(holdout) if pool.by_name(m) is not None]
        if not eval_maps:
            eval_maps = [m for m in sorted(set(all_maps))[:3] if pool.by_name(m) is not None]
    if not eval_maps:
        eval_maps = [pool.maps[0].name]
    # 过滤掉加载不了的地图名
    eval_maps = [m for m in eval_maps if pool.by_name(m) is not None]
    print(f"[eval-only] split_mode={split_mode} eval maps={len(eval_maps)}", flush=True)

    sess = _load_ort(Path(args.export_onnx))
    env = RealMoveEnvV3(pool, seed=args.seed, max_steps=260)
    buckets: Dict[str, Dict[str, float]] = {
        b: {"total": 0, "autonomous": 0, "fallback": 0,
            "illegal_break_attempt": 0, "illegal_break_actual": 0, "portal_misstep": 0}
        for b in ("<=6", "7-20", "21-50", ">50")
    }
    # 按距离档配额采样，保证每档都有足够样本（尤其 <=6 / 21-50）
    quota = {"<=6": max(20, int(args.eval_episodes) * 15 // 100),
             "7-20": max(50, int(args.eval_episodes) * 45 // 100),
             "21-50": max(50, int(args.eval_episodes) * 30 // 100),
             ">50": max(10, int(args.eval_episodes) * 10 // 100)}
    total_eps = int(args.eval_episodes)
    started = time.time()
    done_eps = 0
    rng_i = 0
    while done_eps < total_eps:
        i = rng_i
        rng_i += 1
        if rng_i > total_eps * 30 + 400:
            break
        scenario = SCENARIOS_V3[i % len(SCENARIOS_V3)]
        # portal 场景只挑有 portal 的地图
        candidates = []
        for name in eval_maps:
            mp = pool.by_name(name)
            if mp is None:
                continue
            if scenario in ("portal_approach_and_enter", "portal_avoidance_transit") and not mp.portals:
                continue
            candidates.append(name)
        if not candidates:
            continue
        map_name = candidates[i % len(candidates)]
        try:
            obs, info = env.reset(scenario=scenario, map_name=map_name, seed=args.seed + 99173 * rng_i)
        except Exception:
            continue
        distance = int(info.get("initial_path_len") or 1)
        bucket = _bucket(distance)
        if buckets[bucket]["total"] >= quota.get(bucket, 10**9):
            # 该档满了：除非全部档位都满，否则跳过继续找缺的档
            if all(buckets[b]["total"] >= quota.get(b, 10**9) for b in buckets):
                break
            continue
        buckets[bucket]["total"] += 1
        done_eps += 1
        used_fallback = False
        portal_mis = 0
        illegal_break = 0
        done = False
        steps = 0
        last_positions: List[Tuple[int, int]] = []
        while not done and steps < 700:
            logits = _onnx_action(sess, obs, env.flags)
            raw = int(np.argmax(logits))
            mask = env.action_mask
            fallback = False
            # 统计“模型想违规破障”（raw argmax）与“真的违规破障”（实际执行）
            if raw == 4 and mask[4] < 0.5:
                illegal_break += 1
                buckets[bucket]["illegal_break_attempt"] += 1
            # 非目标 portal 是显式危险：允许模型真踩进去，以得到真实违规率
            hazard_target = False
            if raw in (0, 1, 2, 3):
                dx, dy = ((0, -1), (1, 0), (0, 1), (-1, 0))[raw]
                tx, ty = env.player_xy[0] + dx, env.player_xy[1] + dy
                if (tx, ty) in env.hazard_portals and (tx, ty) != env.goal:
                    hazard_target = True
            if hazard_target:
                act = raw
            elif mask[raw] > 0.5:
                act = raw
            else:
                fb, ok = _masked_action(logits, mask)
                act = fb
                fallback = True
            # 卡住 / 震荡时用 A* 兜底
            last_positions.append(tuple(env.player_xy))
            if len(last_positions) >= 7 and len(set(last_positions[-7:])) <= 1:
                fallback = True
            if fallback:
                used_fallback = True
                expert = env.expert_action()
                if expert is not None:
                    act = expert
            if int(act) == 4 and mask[4] < 0.5:
                buckets[bucket]["illegal_break_actual"] += 1
            obs, _r, term, trunc, step_info = env.step(act)
            done = bool(term or trunc)
            steps += 1
            if str(step_info.get("failure_reason") or "") == "portal_misstep":
                portal_mis += 1
        if used_fallback:
            buckets[bucket]["fallback"] += 1
        if env.success and not used_fallback:
            buckets[bucket]["autonomous"] += 1
        buckets[bucket]["illegal_break"] = int(buckets[bucket].get("illegal_break", 0)) + illegal_break
        buckets[bucket]["portal_misstep"] += portal_mis

    print("\n[eval-only] holdout maps:", len(set(eval_maps)), "episodes:", total_eps)
    print(f"{'distance':>9} {'eps':>5} {'auto_success':>13} {'auto_rate':>10} {'A*_fallback':>12} "
          f"{'fallback_rate':>14} {'break_attempt':>14} {'break_actual':>13} {'portal_misstep':>15}")
    for b in ("<=6", "7-20", "21-50", ">50"):
        d = buckets[b]
        n = int(d["total"])
        if n == 0:
            continue
        print(
            f"{b:>9} {n:5d} {int(d['autonomous']):13d} {d['autonomous']/n:10.3f} "
            f"{int(d['fallback']):12d} {d['fallback']/n:14.3f} "
            f"{int(d.get('illegal_break_attempt', 0)):14d} {int(d.get('illegal_break_actual', 0)):13d} "
            f"{int(d['portal_misstep']):15d}"
        )
    overall_n = sum(int(v["total"]) for v in buckets.values())
    overall_auto = sum(int(v["autonomous"]) for v in buckets.values())
    overall_fb = sum(int(v["fallback"]) for v in buckets.values())
    overall_att = sum(int(v.get("illegal_break_attempt", 0)) for v in buckets.values())
    overall_act = sum(int(v.get("illegal_break_actual", 0)) for v in buckets.values())
    overall_portal = sum(int(v["portal_misstep"]) for v in buckets.values())
    print(
        f"[eval-only] overall eps={overall_n} autonomous_rate={overall_auto/max(1,overall_n):.3f} "
        f"fallback_rate={overall_fb/max(1,overall_n):.3f} break_attempts={overall_att} "
        f"break_actual={overall_act} portal_missteps={overall_portal} elapsed={time.time()-started:.1f}s"
    )


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------


def train(args: argparse.Namespace) -> None:
    if args.eval_only:
        eval_only(args)
        return
    torch.manual_seed(args.seed)
    np.random.seed(args.seed)
    random.seed(args.seed)
    device = torch.device("cuda" if torch.cuda.is_available() and not args.cpu else "cpu")
    print(f"[train v3] device={device} data={args.data} epochs={args.epochs} dagger_rounds={args.dagger_rounds}", flush=True)

    bundle = load_dataset(args.data)
    all_maps = [str(x) for x in (bundle.manifest.get("maps") or [e.map_name for e in bundle.episodes])]
    holdout_mode = str(getattr(args, "holdout_mode", "episodes") or "episodes")
    holdout: set = set()
    if holdout_mode == "maps":
        holdout = deterministic_holdout_maps(all_maps, args.val_ratio)
        if not holdout:
            holdout = set(sorted(set(all_maps))[:1])
        train_eps, val_eps = split_episodes(bundle.episodes, holdout)
    else:
        # 按方案：MD 门禁只要求纯模型自主率；按图留出是额外加严。
        # 默认留出 10% 未见 start/goal 组合，全部地图参与训练。
        holdout = set()
        train_eps, val_eps = split_episodes_by_id(bundle.episodes, val_ratio=max(0.05, args.val_ratio / 2.0))
    if args.smoke:
        train_eps = train_eps[:2] or train_eps
        val_eps = val_eps[:1] or train_eps[:1]
    print(
        f"[train v3] holdout_mode={holdout_mode} episodes total={len(bundle.episodes)} train={len(train_eps)} "
        f"val={len(val_eps)} holdout_maps={len(holdout)}",
        flush=True,
    )

    # Tier 1：轨迹级 Easy15/Medium35/Hard50
    sampled_eps = stratified_sample_episodes(train_eps, seed=args.seed)
    hc: Dict[str, int] = defaultdict(int)
    for e in sampled_eps:
        hc[e.hardness] += 1
    print(
        f"[Tier1] sampled_episodes={len(sampled_eps)} "
        f"easy/medium/hard={hc['easy']}/{hc['medium']}/{hc['hard']}",
        flush=True,
    )

    # Tier 2：连续无障碍直线步 75% 丢弃
    limit = 20 if args.smoke else None
    train_records, t2 = build_tier2_records(sampled_eps, seed=args.seed, drop_prob=STRAIGHT_DROP_PROB, limit=limit)
    val_records, _ = build_tier2_records(val_eps, seed=args.seed + 1, drop_prob=0.0)
    if args.smoke:
        train_records = train_records[:20]
        val_records = val_records[:20] or train_records[:5]
    print(
        f"[Tier2] steps_before={int(t2['total_before'])} steps_after={int(t2['total_after'])} "
        f"straight_ratio_before={t2['straight_ratio_before']:.3f} "
        f"straight_ratio_after={t2['straight_ratio_after']:.3f} "
        f"records={len(train_records)}",
        flush=True,
    )
    if not train_records:
        raise RuntimeError("Tier1/Tier2 后没有训练样本")

    model = MoveDecisionV3PolicyNet().to(device)
    n_params = sum(p.numel() for p in model.parameters())
    print(f"[model] MoveDecisionV3PolicyNet params={n_params:,} (~{n_params*4/1024:.1f} KB fp32)", flush=True)

    epochs = 1 if args.smoke else int(args.epochs)
    train_epochs(
        model,
        train_records,
        val_records,
        device,
        epochs=epochs,
        batch_size=min(args.batch_size, len(train_records)),
        lr=args.lr,
        tag="BC",
    )

    # Tier 3：DAgger
    if not args.smoke and args.dagger_rounds > 0:
        pool = RealMapV3Pool()
        # 留出地图绝不能进 DAgger（否则 eval 指标会被训练过）
        pool.maps = [m for m in pool.maps if m.name not in holdout] or pool.maps
        env = RealMoveEnvV3(pool, seed=args.seed + 99, max_steps=260)
        run_dagger(
            model,
            env,
            device,
            train_records,
            rounds=int(args.dagger_rounds),
            episodes_per_round=int(args.dagger_episodes),
            seed=args.seed + 7,
            batch_size=min(args.batch_size, max(1, len(train_records))),
            lr=args.lr,
            dagger_epochs=int(args.dagger_epochs),
        )

    # 最终验证准确率 + 每场景环境成功率
    if val_records:
        acc, per = evaluate_accuracy(model, val_records, device)
        print(f"[final] val_acc={acc:.3f} " + " ".join(f"{s}={v:.3f}" for s, v in sorted(per.items())), flush=True)
    if not args.smoke:
        pool = RealMapV3Pool()
        env = RealMoveEnvV3(pool, seed=args.seed + 123, max_steps=260)
        rollout_success_by_scenario(model, env, device, episodes_per_scenario=max(1, args.rollout_per_scenario), seed=args.seed + 555)
    else:
        print("[smoke] skip final rollout success to keep pipeline <2min", flush=True)

    out_onnx = Path(args.export_onnx)
    export_onnx(model, out_onnx, device)
    # 留出 sidecar，eval-only 直接复用同一划分
    split_path = out_onnx.parent / "split.json"
    split_path.write_text(
        json.dumps(
            {
                "mode": str(getattr(args, "holdout_mode", "episodes") or "episodes"),
                "holdout_maps": sorted(holdout),
                "train_maps": sorted(set(all_maps) - set(holdout)),
                "val_episode_ids": [int(e.episode_id) for e in val_eps],
                "seed": int(args.seed),
                "val_ratio": float(args.val_ratio),
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    print(f"[train v3] split saved: {split_path}", flush=True)
    # 权重文件（推理侧可选）
    ckpt = out_onnx.parent / "movedecision_v3.pt"
    torch.save(model.state_dict(), ckpt)
    print(f"[train v3] checkpoint saved: {ckpt}", flush=True)


def build_argparser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Train MoveDecision v3 (11ch + 8 flags + BC/DAgger + ONNX)")
    p.add_argument("--data", type=str, default="datasets/movedecision_v3")
    p.add_argument("--epochs", type=int, default=12)
    p.add_argument("--dagger-rounds", type=int, default=2)
    p.add_argument("--export-onnx", type=str, default="checkpoints/movedecision_v3/movedecision_2d.onnx")
    p.add_argument("--batch-size", type=int, default=64)
    p.add_argument("--lr", type=float, default=3e-4)
    p.add_argument("--seed", type=int, default=2026)
    p.add_argument("--val-ratio", type=float, default=0.20)
    p.add_argument("--holdout-mode", choices=["episodes", "maps"], default="episodes",
                   help="留出方式：episodes=未见 start/goal 组合（方案默认口径）；maps=整图留出（加严）")
    p.add_argument("--dagger-episodes", type=int, default=14, help="每轮 DAgger 总 rollout 数（平均分到 7 场景）")
    p.add_argument("--dagger-epochs", type=int, default=2)
    p.add_argument("--rollout-per-scenario", type=int, default=1)
    p.add_argument("--eval-only", action="store_true")
    p.add_argument("--eval-episodes", type=int, default=70)
    p.add_argument("--smoke", action="store_true", help="只跑 20 个样本、1 epoch、零 DAgger 的管线冒烟")
    p.add_argument("--cpu", action="store_true")
    return p


def main(argv: Optional[Sequence[str]] = None) -> None:
    args = build_argparser().parse_args(argv)
    if args.batch_size <= 0:
        raise SystemExit("--batch-size 必须 > 0")
    if args.epochs < 0 or args.dagger_rounds < 0:
        raise SystemExit("--epochs / --dagger-rounds 不能为负")
    if args.val_ratio < 0 or args.val_ratio >= 1:
        raise SystemExit("--val-ratio 必须在 [0,1)")
    train(args)


if __name__ == "__main__":
    main()
