# -*- coding: utf-8 -*-
"""合并多份 movedecision_v3 采集目录：episode id 重编号避免冲突，输出统一数据集。

    python scripts/tools/merge_movedecision_v3.py --inputs a b --out merged
"""
from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

import numpy as np


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--inputs", nargs="+", required=True)
    p.add_argument("--out", required=True)
    args = p.parse_args()

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    next_eid = 0
    total_steps = 0
    per_scenario: dict = {}
    files_out = 0
    for raw in args.inputs:
        root = Path(raw)
        for shard in sorted(root.glob("*.npz")):
            with np.load(shard, allow_pickle=False) as z:
                obs = z["obs"]
                flags = z["flags"]
                actions = z["actions"]
                crit = z["is_critical"]
                weight = z["weight"]
                eps = z["episode"].copy()
                scen = z["scenario"]
                maps = z["map"]
            # 该分片里的每个旧 episode 重新编号
            old_ids = sorted(set(int(v) for v in eps))
            remap = {}
            for old in old_ids:
                remap[old] = next_eid
                next_eid += 1
            new_eps = np.asarray([remap[int(v)] for v in eps], dtype=np.int32)
            name = shard.stem
            out_path = out / f"{name}__{root.name}.npz"
            np.savez_compressed(
                out_path,
                obs=obs, flags=flags, actions=actions,
                is_critical=crit, weight=weight,
                episode=new_eps, scenario=scen, map=maps,
            )
            files_out += 1
            total_steps += int(len(actions))
            for s in sorted(set(str(v, 'utf-8') if isinstance(v, bytes) else str(v) for v in scen)):
                per_scenario[s] = per_scenario.get(s, 0) + int(sum(1 for v in scen if (str(v,'utf-8') if isinstance(v,bytes) else str(v)) == s))
        print(f"[merge] {root} -> done (cumulative episodes={next_eid}, steps={total_steps})")

    manifest = {
        "version": 3,
        "format": "movedecision_v3",
        "merged_from": [str(r) for r in args.inputs],
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "episodes": next_eid,
        "steps": total_steps,
        "files": files_out,
        "file_list": sorted(p.name for p in out.glob("*.npz")),
        "maps": sorted({str(m, "utf-8") if isinstance(m, bytes) else str(m)
                        for shard in sorted(out.glob("*.npz"))
                        for m in np.load(shard, allow_pickle=False)["map"]}),
        "scenario_step_counts": per_scenario,
    }
    (out / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[merge] wrote {out}/manifest.json episodes={next_eid} steps={total_steps} files={files_out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
