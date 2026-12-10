# -*- coding: utf-8 -*-
"""MoveDecision v3 本地验收：ONNX 加载 / CPU 延迟 / 与专家动作一致率 / 关键步一致率。

只读本地文件，不训练、不需要游戏：
    runtime\\311\\python.exe scripts\\test_movedecision_v3_local.py \
        --onnx plugins\\stardew_embodiment\\checkpoints\\movedecision_v3\\movedecision_2d.onnx \
        --data plugins\\stardew_embodiment\\datasets\\movedecision_v3

门禁（方案 §3/§7）：
- ONNX < 1MB
- CPU 单次推理 < 2 ms（本机实测，p95 口径也打印）
- 专家动作一致率 ≥ 0.90；关键决策步一致率 ≥ 0.90
- BREAK / INTERACT 两类不能为 0 召回
"""
from __future__ import annotations

import argparse
import json
import time
from pathlib import Path
from typing import Dict, List

import numpy as np


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--onnx", type=Path, required=True)
    parser.add_argument("--data", type=Path, required=True)
    parser.add_argument("--max-samples", type=int, default=20000)
    parser.add_argument("--latency-runs", type=int, default=200)
    parser.add_argument("--out", type=Path, default=None)
    args = parser.parse_args()

    import onnxruntime as ort

    size = args.onnx.stat().st_size
    print(f"[onnx] {args.onnx} size={size/1024:.1f} KB")
    sess = ort.InferenceSession(str(args.onnx), providers=["CPUExecutionProvider"])
    inputs = [(i.name, i.shape) for i in sess.get_inputs()]
    outputs = [(o.name, o.shape) for o in sess.get_outputs()]
    print(f"[onnx] inputs={inputs} outputs={outputs}")

    obs = np.zeros((1, 11, 21, 21), dtype=np.float32)
    flags = np.zeros((1, 8), dtype=np.float32)
    feed_name = [i.name for i in sess.get_inputs()]
    # 延迟
    for _ in range(10):
        sess.run(None, {feed_name[0]: obs, feed_name[1]: flags})
    lat: List[float] = []
    for _ in range(args.latency_runs):
        t0 = time.perf_counter()
        sess.run(None, {feed_name[0]: obs, feed_name[1]: flags})
        lat.append((time.perf_counter() - t0) * 1000.0)
    lat_arr = np.asarray(lat)
    print(f"[latency] mean={lat_arr.mean():.3f} ms  p50={np.percentile(lat_arr,50):.3f}  "
          f"p95={np.percentile(lat_arr,95):.3f}  max={lat_arr.max():.3f}")

    # 与专家动作一致率（离线数据）
    files = sorted(args.data.glob("*.npz"))
    if not files:
        print(f"[data] 没有 npz：{args.data}")
        return 2
    total = crit_total = correct = crit_correct = 0
    per_action = {a: {"n": 0, "hit": 0} for a in range(7)}
    action_names = ["up", "right", "down", "left", "break", "interact", "wait"]
    for path in files:
        with np.load(path, allow_pickle=False) as z:
            x = z["obs"]
            f = z["flags"]
            y = z["actions"]
            crit = z["is_critical"] if "is_critical" in z else np.zeros(len(y), dtype=bool)
        n = len(y)
        if n == 0:
            continue
        take = min(n, max(1, args.max_samples - total))
        for i in range(take):
            logits = sess.run(None, {feed_name[0]: x[i:i+1].astype(np.float32),
                                     feed_name[1]: f[i:i+1].astype(np.float32)})[0][0]
            pred = int(np.argmax(logits))
            gold = int(y[i])
            total += 1
            per_action[gold]["n"] += 1
            if pred == gold:
                correct += 1
                per_action[gold]["hit"] += 1
            if bool(crit[i]):
                crit_total += 1
                if pred == gold:
                    crit_correct += 1
        if total >= args.max_samples:
            break

    acc = correct / max(1, total)
    crit_acc = crit_correct / max(1, crit_total)
    print(f"[agreement] samples={total} acc={acc:.4f} | critical={crit_total} crit_acc={crit_acc:.4f}")
    for a in range(7):
        d = per_action[a]
        rec = d["hit"] / d["n"] if d["n"] else float("nan")
        print(f"  {action_names[a]:9s} n={d['n']:6d} recall={rec:.3f}")

    checks = {
        "onnx_under_1mb": size < 1024 * 1024,
        "cpu_latency_under_2ms": float(np.percentile(lat_arr, 95)) < 2.0,
        "agreement_ge_0.90": acc >= 0.90,
        "critical_agreement_ge_0.90": crit_acc >= 0.90,
        "break_recall_gt_0": per_action[4]["n"] == 0 or per_action[4]["hit"] > 0,
        "interact_recall_gt_0": per_action[5]["n"] == 0 or per_action[5]["hit"] > 0,
    }
    for k, v in checks.items():
        print(f"[{'PASS' if v else 'FAIL'}] {k}")
    report = {
        "onnx": str(args.onnx), "size_bytes": size,
        "latency_ms": {"mean": float(lat_arr.mean()), "p50": float(np.percentile(lat_arr, 50)),
                       "p95": float(np.percentile(lat_arr, 95)), "max": float(lat_arr.max())},
        "samples": total, "agreement": acc, "critical_samples": crit_total, "critical_agreement": crit_acc,
        "per_action": {action_names[a]: per_action[a] for a in range(7)},
        "checks": checks, "passed": all(checks.values()),
    }
    out = args.out or (args.onnx.parent / "local_acceptance.json")
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[report] {out}")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
