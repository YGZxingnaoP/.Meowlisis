# -*- coding: utf-8 -*-
"""MoveDecision 训练：真实地图 A* 专家 → BC → DAgger → ONNX。

保留原方法（CoordConv + Player-Cell Gather + 类别平衡 + 势能差分环境 + 动作掩码）；
只把输入从 14x10 玩具地图换成真实地图的 21x21 自我中心窗口。
"""
from __future__ import annotations

import argparse
from pathlib import Path
from typing import Optional, Tuple

import numpy as np
import torch
import torch.nn as nn
import torch.nn.functional as F
from torch.utils.data import DataLoader, TensorDataset

from collect_movedecision_data import SCENARIOS, astar_next_action
from sim_env_2d import ACTIONS, StardewMove2DEnv

try:
    from real_map_pool import RealMapPool
    from real_env_2d import RealStardewMove2DEnv
except ImportError:
    RealMapPool = None
    RealStardewMove2DEnv = None


class ResidualBlock2D(nn.Module):
    def __init__(self, channels: int) -> None:
        super().__init__()
        self.conv1 = nn.Conv2d(channels, channels, kernel_size=3, padding=1, bias=False)
        self.bn1 = nn.BatchNorm2d(channels)
        self.conv2 = nn.Conv2d(channels, channels, kernel_size=3, padding=1, bias=False)
        self.bn2 = nn.BatchNorm2d(channels)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        out = F.relu(self.bn1(self.conv1(x)))
        out = self.bn2(self.conv2(out))
        return F.relu(out + x)


class MoveDecision2DPolicyNet(nn.Module):
    """输入: grid_2d (B, 8, 21, 21) + policy_flags (B, 4)；输出动作 logits 与状态价值。"""

    def __init__(self, in_channels: int = 8, num_actions: int = len(ACTIONS)) -> None:
        super().__init__()
        self.stem = nn.Sequential(
            nn.Conv2d(in_channels + 2, 48, kernel_size=3, padding=1, bias=False),
            nn.BatchNorm2d(48),
            nn.ReLU(inplace=True),
        )
        self.blocks = nn.Sequential(
            ResidualBlock2D(48),
            ResidualBlock2D(48),
            ResidualBlock2D(48),
        )
        self.flag_mlp = nn.Sequential(nn.Linear(4, 32), nn.ReLU(inplace=True))
        self.head = nn.Sequential(nn.Linear(48 + 48 + 32, 128), nn.ReLU(inplace=True))
        self.policy_head = nn.Linear(128, num_actions)
        self.value_head = nn.Linear(128, 1)

    def _append_coord_channels(self, grid_2d: torch.Tensor) -> torch.Tensor:
        b, _, h, w = grid_2d.shape
        device, dtype = grid_2d.device, grid_2d.dtype
        xs = torch.linspace(-1.0, 1.0, w, device=device, dtype=dtype).view(1, 1, 1, w).expand(b, 1, h, w)
        ys = torch.linspace(-1.0, 1.0, h, device=device, dtype=dtype).view(1, 1, h, 1).expand(b, 1, h, w)
        return torch.cat([grid_2d, xs, ys], dim=1)

    def forward(self, grid_2d: torch.Tensor, policy_flags: torch.Tensor) -> Tuple[torch.Tensor, torch.Tensor]:
        x = self._append_coord_channels(grid_2d)
        feat = self.blocks(self.stem(x))
        global_pool = feat.mean(dim=(-2, -1))
        player_mask = (grid_2d[:, 7:8, :, :] > 0.85).to(feat.dtype)
        mask_sum = player_mask.sum(dim=(-2, -1)).clamp(min=1.0)
        player_local = (feat * player_mask).sum(dim=(-2, -1)) / mask_sum
        flag_feat = self.flag_mlp(policy_flags)
        hidden = self.head(torch.cat([player_local, global_pool, flag_feat], dim=-1))
        return self.policy_head(hidden), self.value_head(hidden)


def _make_env(scenario: str, real_world: Optional[Path]):
    if real_world and RealMapPool is not None and (Path(real_world) / "maps").is_dir():
        return RealStardewMove2DEnv(RealMapPool(real_world), scenario=scenario, window_size=21, max_steps=160)
    return StardewMove2DEnv(scenario=scenario, max_steps=80)


def build_bc_arrays(episodes_per_scenario: int = 60, real_world: Optional[Path] = None) -> Tuple[list, list, list]:
    grids, flags, acts = [], [], []
    for s_idx, scenario in enumerate(SCENARIOS):
        env = _make_env(scenario, real_world)
        for ep in range(episodes_per_scenario):
            obs, _ = env.reset(seed=s_idx * 100000 + ep)
            ep_grids, ep_flags, ep_acts = [], [], []
            done = False
            while not done:
                act = astar_next_action(
                    env.grid,
                    (env.player_pos[0], env.player_pos[1]),
                    (env.target_pos[0], env.target_pos[1]),
                    env.allow_destroy,
                )
                ep_grids.append(obs["grid_2d"])
                ep_flags.append(obs["policy_flags"])
                ep_acts.append(act)
                obs, _, term, trunc, _ = env.step(act)
                done = term or trunc
            # 只把成功走完的专家轨迹送入 BC；失败/卡死轨迹会教坏模型。
            if term:
                grids.extend(ep_grids)
                flags.extend(ep_flags)
                acts.extend(ep_acts)
    return grids, flags, acts


def _train_epochs(
    model: MoveDecision2DPolicyNet,
    grids: list,
    flags: list,
    acts: list,
    device: torch.device,
    epochs: int,
    batch_size: int,
    lr: float,
    tag: str,
) -> None:
    dataset = TensorDataset(
        torch.from_numpy(np.stack(grids)),
        torch.from_numpy(np.stack(flags)),
        torch.tensor(acts, dtype=torch.long),
    )
    loader = DataLoader(dataset, batch_size=batch_size, shuffle=True)
    all_acts = dataset.tensors[2]
    counts = torch.bincount(all_acts, minlength=len(ACTIONS)).float().clamp(min=1.0)
    class_weights = (counts.sum() / (len(ACTIONS) * counts)).clamp(max=5.0).to(device)
    optimizer = torch.optim.AdamW(model.parameters(), lr=lr, weight_decay=1e-4)

    for epoch in range(1, epochs + 1):
        model.train()
        total_loss, correct, count = 0.0, 0, 0
        for g, f, y in loader:
            g, f, y = g.to(device), f.to(device), y.to(device)
            logits, _ = model(g, f)
            loss = F.cross_entropy(logits, y, weight=class_weights)
            optimizer.zero_grad()
            loss.backward()
            optimizer.step()
            total_loss += float(loss.item()) * len(y)
            correct += int((logits.argmax(dim=-1) == y).sum().item())
            count += len(y)
        print(f"[{tag} Epoch {epoch:02d}/{epochs}] loss={total_loss/count:.4f} acc={correct/count:.3f}")


def run_dagger_rounds(
    model: MoveDecision2DPolicyNet,
    grids: list,
    flags: list,
    acts: list,
    device: torch.device,
    rounds: int = 2,
    episodes_per_round: int = 25,
    batch_size: int = 64,
    real_world: Optional[Path] = None,
) -> None:
    for r in range(1, rounds + 1):
        model.eval()
        added = 0
        successes = 0
        total_eps = 0
        for s_idx, scenario in enumerate(SCENARIOS):
            env = _make_env(scenario, real_world)
            for ep in range(episodes_per_round):
                obs, _ = env.reset(seed=900000 + r * 10000 + s_idx * 500 + ep)
                done = False
                total_eps += 1
                while not done:
                    g_t = torch.from_numpy(obs["grid_2d"]).unsqueeze(0).to(device)
                    f_t = torch.from_numpy(obs["policy_flags"]).unsqueeze(0).to(device)
                    with torch.no_grad():
                        logits, _ = model(g_t, f_t)
                    mask = env.get_action_mask()
                    masked_logits = logits[0].cpu().numpy()
                    masked_logits[~mask] = -1e9
                    policy_act = int(np.argmax(masked_logits))
                    expert_act = astar_next_action(
                        env.grid,
                        (env.player_pos[0], env.player_pos[1]),
                        (env.target_pos[0], env.target_pos[1]),
                        env.allow_destroy,
                    )
                    if policy_act != expert_act:
                        grids.append(obs["grid_2d"])
                        flags.append(obs["policy_flags"])
                        acts.append(expert_act)
                        added += 1
                    obs, _, term, trunc, _ = env.step(policy_act)
                    done = term or trunc
                    if term:
                        successes += 1
        print(
            f"[DAgger Round {r}/{rounds}] rollout_sr={successes/max(1, total_eps):.3f} | "
            f"relabelled_states={added} | total_dataset={len(acts)}"
        )
        if added > 0:
            _train_epochs(model, grids, flags, acts, device, epochs=3, batch_size=batch_size, lr=1.5e-4, tag=f"DAgger-R{r}")


def train_bc_and_export(
    out_dir: Path,
    epochs: int = 12,
    batch_size: int = 64,
    dagger_rounds: int = 2,
    episodes_per_scenario: int = 60,
    real_world: Optional[Path] = None,
) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    print(f"device={device} | real_world={real_world} | episodes/scenario={episodes_per_scenario}")
    grids, flags, acts = build_bc_arrays(episodes_per_scenario=episodes_per_scenario, real_world=real_world)
    print(f"BC transitions={len(acts)} | sample_shape={np.asarray(grids[0]).shape}")

    model = MoveDecision2DPolicyNet().to(device)
    _train_epochs(model, grids, flags, acts, device, epochs=epochs, batch_size=batch_size, lr=3e-4, tag="BC")

    if dagger_rounds > 0:
        run_dagger_rounds(
            model, grids, flags, acts, device, rounds=dagger_rounds,
            batch_size=batch_size, real_world=real_world,
        )

    ckpt_path = out_dir / "movedecision_2d_bc_dagger.pt"
    torch.save(model.state_dict(), ckpt_path)

    model.eval().cpu()
    dummy_grid = torch.zeros(1, 8, 21, 21)
    dummy_flag = torch.zeros(1, 4)
    onnx_path = out_dir / "movedecision_2d.onnx"
    torch.onnx.export(
        model,
        (dummy_grid, dummy_flag),
        str(onnx_path),
        input_names=["grid_2d", "policy_flags"],
        output_names=["action_logits", "state_value"],
        dynamic_axes={"grid_2d": {0: "batch", 2: "height", 3: "width"}},
        opset_version=17,
        dynamo=False,
    )
    print(f"BC + DAgger 完成，权重：{ckpt_path}，ONNX：{onnx_path}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", type=Path, default=Path(__file__).resolve().parents[1] / "checkpoints" / "movedecision")
    parser.add_argument("--epochs", type=int, default=12)
    parser.add_argument("--batch-size", type=int, default=64)
    parser.add_argument("--dagger-rounds", type=int, default=2)
    parser.add_argument("--episodes-per-scenario", type=int, default=60)
    parser.add_argument("--real-world", type=Path, default=Path(__file__).resolve().parents[1] / "datasets" / "real_world")
    args = parser.parse_args()
    real = args.real_world if args.real_world.is_dir() else None
    train_bc_and_export(
        args.out,
        epochs=args.epochs,
        batch_size=args.batch_size,
        dagger_rounds=args.dagger_rounds,
        episodes_per_scenario=args.episodes_per_scenario,
        real_world=real,
    )
