# -*- coding: utf-8 -*-
"""对本机 WT 预测文件算四项指标：schema 完整率 / 四态 / 目的地 / 原语 / 序列级一致。

    python scripts/wt_local_report.py outputs/wt_r2_ck400.jsonl
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

REQUIRED = ["schema_version", "map", "destination_resolution_mode", "semantic_intent", "destination",
            "move_strategy", "arrival_action", "relevant_objects", "dynamic_entities_summary",
            "environment_summary", "needs_escalation"]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("path")
    ap.add_argument("--label", default="")
    args = ap.parse_args()
    rows = [json.loads(l) for l in Path(args.path).read_text(encoding="utf-8").splitlines() if l.strip()]
    n = len(rows)
    if not n:
        print("空文件")
        return 2
    stats = {"schema": 0, "mode": 0, "dest": 0, "prim": 0, "escal": 0, "exact": 0}
    for r in rows:
        pred = r.get("parsed") or {}
        gold = json.loads(r["gold"])
        if all(k in pred for k in REQUIRED):
            stats["schema"] += 1
        if pred.get("destination_resolution_mode") == gold.get("destination_resolution_mode"):
            stats["mode"] += 1
        pm = (pred.get("destination") or {}).get("map_name")
        gm = (gold.get("destination") or {}).get("map_name")
        if pm and pm == gm:
            stats["dest"] += 1
        pp = (pred.get("arrival_action") or {}).get("primitive_cmd")
        gp = (gold.get("arrival_action") or {}).get("primitive_cmd")
        if pp == gp:
            stats["prim"] += 1
        pe_raw = pred.get("needs_escalation")
        pe = pe_raw.get("required") if isinstance(pe_raw, dict) else pe_raw
        ge_raw = gold.get("needs_escalation")
        ge = ge_raw.get("required") if isinstance(ge_raw, dict) else ge_raw
        if pe == ge:
            stats["escal"] += 1
        if json.dumps(pred, ensure_ascii=False, sort_keys=True) == json.dumps(gold, ensure_ascii=False, sort_keys=True):
            stats["exact"] += 1
    label = args.label or Path(args.path).stem
    print(f"=== {label}（{n} 条）===")
    for key, name in (("schema", "schema 完整率"), ("mode", "四态准确率"), ("dest", "目的地命中"),
                      ("prim", "原语准确率"), ("escal", "needs_escalation 准确率"),
                      ("exact", "序列级完全一致")):
        print(f"  {name:24s} {stats[key]:3d}/{n} = {stats[key]/n:.1%}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
