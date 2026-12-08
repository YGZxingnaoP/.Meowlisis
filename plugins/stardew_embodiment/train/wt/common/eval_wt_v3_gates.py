"""WT v3 木桶门禁：12 动作族逐族 F1 + 关键混淆红线（任一不达标即阻断上线）。"""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Dict, List, Tuple

PLUGIN_ROOT = Path(__file__).resolve().parents[3]
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from agent.grounding.wt_taxonomy import (
    ACTION_FAMILIES,
    CRITICAL_CONFUSION_CAPS,
    PER_FAMILY_F1_GATES,
    primitive_to_family,
)

def family_of(output: Dict[str, Any]) -> str:
    mode = str(output.get("destination_resolution_mode") or "")
    primitive = str((output.get("arrival_action") or {}).get("primitive_cmd") or "")
    return primitive_to_family(primitive, mode)

def evaluate(rows: List[Dict[str, Any]]) -> Tuple[bool, Dict[str, Any]]:
    total = len(rows)
    if total == 0:
        return False, {"passed": False, "failures": ["预测文件为空"]}

    tp: Counter = Counter()
    fp: Counter = Counter()
    fn: Counter = Counter()
    support: Counter = Counter()
    confusion: Dict[str, Counter] = defaultdict(Counter)
    json_ok = 0
    unknown_ok = 0
    hallucinations = 0
    failures: List[str] = []

    for row in rows:
        gold = row.get("gold")
        if not isinstance(gold, dict):
            raise RuntimeError(f"gold 不是对象: {str(gold)[:120]}")
        g_family = family_of(gold)
        support[g_family] += 1
        pred = row.get("pred")
        if not isinstance(pred, dict):
            fn[g_family] += 1
            confusion[g_family]["parse_error"] += 1
            continue
        json_ok += 1
        if bool(row.get("hallucinated")):
            hallucinations += 1
        if (pred.get("environment_summary") or {}).get("target_accessibility") == "unknown":
            unknown_ok += 1
        try:
            p_family = family_of(pred)
        except ValueError:
            p_family = "unknown"
        confusion[g_family][p_family] += 1
        if p_family == g_family:
            tp[g_family] += 1
        else:
            fn[g_family] += 1
            fp[p_family] += 1

    if json_ok != total:
        failures.append(f"JSON 合法率 {json_ok}/{total} != 100%")
    if hallucinations:
        failures.append(f"检测到 {hallucinations} 条幻觉实体/坐标（红线为 0）")
    if unknown_ok != total:
        failures.append(f"target_accessibility=='unknown' 覆盖率 {unknown_ok}/{total} != 100%")

    family_f1: Dict[str, float] = {}
    for family in ACTION_FAMILIES:
        gate = PER_FAMILY_F1_GATES[family]
        if support[family] == 0:
            failures.append(f"动作族 {family} 测试样本数为 0（禁止放行）")
            family_f1[family] = 0.0
            continue
        precision = tp[family] / max(1, tp[family] + fp[family])
        recall = tp[family] / max(1, tp[family] + fn[family])
        f1 = (2 * precision * recall / (precision + recall)) if (precision + recall) > 0 else 0.0
        family_f1[family] = round(f1, 4)
        if f1 < gate:
            failures.append(f"动作族 {family} F1={f1:.4f} < 门禁 {gate:.2f}")

    confusion_report: Dict[str, float] = {}
    for (g_family, p_family), cap in CRITICAL_CONFUSION_CAPS.items():
        if support[g_family] == 0:
            continue
        rate = confusion[g_family][p_family] / support[g_family]
        confusion_report[f"{g_family}->{p_family}"] = round(rate, 4)
        if rate > cap:
            failures.append(f"混淆超标 {g_family} -> {p_family}: {rate:.3f} > {cap:.2f}")

    passed = not failures
    return passed, {
        "passed": passed,
        "total": total,
        "family_support": dict(support),
        "family_f1": family_f1,
        "critical_confusion": confusion_report,
        "json_valid": json_ok,
        "hallucinations": hallucinations,
        "failures": failures,
    }

def main() -> int:
    parser = argparse.ArgumentParser(description="WT v3 12 动作族木桶门禁")
    parser.add_argument("--preds", type=Path, required=True)
    parser.add_argument("--report", type=Path, default=None)
    args = parser.parse_args()
    rows = [json.loads(line) for line in args.preds.read_text(encoding="utf-8").splitlines() if line.strip()]
    passed, report = evaluate(rows)
    text = json.dumps(report, ensure_ascii=False, indent=2)
    print(text)
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(text, encoding="utf-8")
    return 0 if passed else 2

if __name__ == "__main__":
    raise SystemExit(main())
