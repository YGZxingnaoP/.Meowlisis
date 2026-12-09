#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""patches_v31/predict_and_gate_wt_v31.py
替换 d224ed6 predict_wt_v3.py + eval_wt_v3_gates.py 的薄弱校验：
  1. 推理强制 enable_thinking=False（与训练和线上一致）；
  2. 对每一条预测真正调用 WorldTranslatorV3Service.validate_output(wt_input, out)；
  3. 强制验收：
     - 真实 validate_output() 通过率 >= 99.5%（JSON 100%、幻觉 = 0）；
     - 12 动作族 F1 达标 + 21 原语全部 support > 0 且单项 F1 >= 0.88；
     - search_candidates_unknown_location F1 >= 0.90；
     - escalate_to_main_llm Precision >= 0.92 & Recall >= 0.92；
     - 显式 location_hint 服从率 >= 98%。
"""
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

from agent.grounding.wt_index import GroundedWorldIndex
from agent.grounding.wt_service import WorldTranslatorV3Service
from agent.grounding.wt_taxonomy import (
    ACTION_FAMILIES,
    CRITICAL_CONFUSION_CAPS,
    LOCAL_PRIMITIVES,
    PER_FAMILY_F1_GATES,
    primitive_to_family,
)
from agent.perception.world_data import get_world_data

EXTENDED_CONFUSION_CAPS = dict(CRITICAL_CONFUSION_CAPS, **{
    ("water_crops", "harvest"): 0.03,
    ("plant_seeds", "harvest"): 0.03,
    ("till_area", "harvest"): 0.03,
})


def _f1(tp: int, fp: int, fn: int) -> float:
    p = tp / max(1, tp + fp)
    r = tp / max(1, tp + fn)
    return round((2 * p * r / (p + r)) if (p + r) > 0 else 0.0, 4)


def evaluate_v31(rows: List[Dict[str, Any]], service: WorldTranslatorV3Service) -> Tuple[bool, Dict[str, Any]]:
    total = len(rows)
    if total == 0:
        return False, {"passed": False, "failures": ["测试集为空"]}

    json_ok = 0
    validate_ok = 0
    unknown_acc_ok = 0
    loc_hint_total = 0
    loc_hint_ok = 0

    fam_tp, fam_fp, fam_fn, fam_sup = Counter(), Counter(), Counter(), Counter()
    prim_tp, prim_fp, prim_fn, prim_sup = Counter(), Counter(), Counter(), Counter()
    mode_tp, mode_fp, mode_fn, mode_sup = Counter(), Counter(), Counter(), Counter()
    esc_tp = esc_fp = esc_fn = 0
    confusion: Dict[str, Counter] = defaultdict(Counter)
    prim_confusion: Dict[str, Counter] = defaultdict(Counter)
    reject_samples: List[Dict[str, Any]] = []

    for row in rows:
        wt_input = row["wt_input"]
        gold = row["gold"]
        raw_pred = row.get("raw_text") or (json.dumps(row["pred"], ensure_ascii=False) if isinstance(row.get("pred"), dict) else "")

        g_mode = str(gold["destination_resolution_mode"])
        g_prim = str(gold["arrival_action"]["primitive_cmd"])
        g_fam = primitive_to_family(g_prim, g_mode)
        g_esc = g_mode == "escalate_to_main_llm"

        fam_sup[g_fam] += 1
        prim_sup[g_prim] += 1
        mode_sup[g_mode] += 1

        hint_loc = str(((wt_input.get("macro_step") or {}).get("target_hint") or {}).get("location_hint") or "unknown")
        check_loc = (hint_loc not in ("", "unknown")) and (not g_esc)
        if check_loc:
            loc_hint_total += 1

        try:
            parsed = service._parse_wt_json(raw_pred, step_id=str(row.get("id") or "eval"))
            json_ok += 1
        except Exception as exc:
            fam_fn[g_fam] += 1
            prim_fn[g_prim] += 1
            mode_fn[g_mode] += 1
            if g_esc:
                esc_fn += 1
            if len(reject_samples) < 20:
                reject_samples.append({"id": row.get("id"), "errors": [f"parse_error: {exc}"]})
            continue

        report = service.validate_output(wt_input, parsed)
        if report.valid:
            validate_ok += 1
        elif len(reject_samples) < 20:
            reject_samples.append({"id": row.get("id"), "errors": report.errors})

        if (parsed.environment_summary or {}).get("target_accessibility") == "unknown":
            unknown_acc_ok += 1

        p_mode = str(parsed.destination_resolution_mode)
        p_prim = str(parsed.arrival_action.primitive_cmd)
        p_esc = p_mode == "escalate_to_main_llm"
        try:
            p_fam = primitive_to_family(p_prim, p_mode)
        except ValueError:
            p_fam = "unknown"

        if check_loc and str(parsed.destination.map_name or "") == hint_loc:
            loc_hint_ok += 1

        confusion[g_fam][p_fam] += 1
        prim_confusion[g_prim][p_prim] += 1

        if p_fam == g_fam:
            fam_tp[g_fam] += 1
        else:
            fam_fn[g_fam] += 1
            fam_fp[p_fam] += 1

        if p_prim == g_prim:
            prim_tp[g_prim] += 1
        else:
            prim_fn[g_prim] += 1
            prim_fp[p_prim] += 1

        if p_mode == g_mode:
            mode_tp[g_mode] += 1
        else:
            mode_fn[g_mode] += 1
            mode_fp[p_mode] += 1

        if g_esc and p_esc:
            esc_tp += 1
        elif g_esc and not p_esc:
            esc_fn += 1
        elif not g_esc and p_esc:
            esc_fp += 1

    failures: List[str] = []
    if json_ok != total:
        failures.append(f"JSON 合法率 {json_ok}/{total} != 100%")
    val_rate = validate_ok / total
    if val_rate < 0.995:
        failures.append(f"真实 validate_output() 通过率 {val_rate:.4f} < 0.9950")
    if unknown_acc_ok != total:
        failures.append(f"target_accessibility=='unknown' 覆盖 {unknown_acc_ok}/{total} != 100%")

    family_f1 = {}
    for fam in ACTION_FAMILIES:
        f1 = _f1(fam_tp[fam], fam_fp[fam], fam_fn[fam])
        family_f1[fam] = f1
        if fam_sup[fam] == 0:
            failures.append(f"动作族 {fam} support=0")
        elif f1 < PER_FAMILY_F1_GATES[fam]:
            failures.append(f"动作族 {fam} F1={f1:.4f} < {PER_FAMILY_F1_GATES[fam]:.2f}")

    primitive_f1 = {}
    for prim in sorted(LOCAL_PRIMITIVES):
        f1 = _f1(prim_tp[prim], prim_fp[prim], prim_fn[prim])
        primitive_f1[prim] = f1
        if prim_sup[prim] == 0:
            failures.append(f"原语 {prim} 测试集 support=0（存在覆盖盲区）")
        elif f1 < 0.88:
            failures.append(f"原语 {prim} F1={f1:.4f} < 0.88（检查是否发生捷径塌缩）")

    search_f1 = _f1(
        mode_tp["search_candidates_unknown_location"],
        mode_fp["search_candidates_unknown_location"],
        mode_fn["search_candidates_unknown_location"],
    )
    if mode_sup["search_candidates_unknown_location"] == 0 or search_f1 < 0.90:
        failures.append(f"search_candidates_unknown_location F1={search_f1:.4f} < 0.90")

    esc_p = esc_tp / max(1, esc_tp + esc_fp)
    esc_r = esc_tp / max(1, esc_tp + esc_fn)
    if esc_p < 0.92 or esc_r < 0.92:
        failures.append(f"升级红线未达标: Precision={esc_p:.4f}, Recall={esc_r:.4f} (均需 >= 0.92)")

    loc_rate = loc_hint_ok / max(1, loc_hint_total)
    if loc_hint_total == 0 or loc_rate < 0.98:
        failures.append(f"显式 location_hint 服从率 {loc_rate:.4f} < 0.98 (total={loc_hint_total})")

    for (g_k, p_k), cap in EXTENDED_CONFUSION_CAPS.items():
        if g_k in prim_sup and prim_sup[g_k] > 0:
            rate = prim_confusion[g_k][p_k] / prim_sup[g_k]
            if rate > cap:
                failures.append(f"原语混淆超标 {g_k}->{p_k}: {rate:.3f} > {cap:.2f}")
        elif fam_sup[g_k] > 0:
            rate = confusion[g_k][p_k] / fam_sup[g_k]
            if rate > cap:
                failures.append(f"动作族混淆超标 {g_k}->{p_k}: {rate:.3f} > {cap:.2f}")

    return (not failures), {
        "passed": not failures,
        "total": total,
        "json_valid_rate": round(json_ok / total, 4),
        "real_validate_output_rate": round(val_rate, 4),
        "location_hint_obey_rate": round(loc_rate, 4),
        "escalation_precision": round(esc_p, 4),
        "escalation_recall": round(esc_r, 4),
        "search_candidates_mode_f1": search_f1,
        "family_f1": family_f1,
        "primitive_f1": primitive_f1,
        "failures": failures,
        "reject_samples_preview": reject_samples,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="WT v3.1 真实 validate_output + 21 原语硬门禁")
    ap.add_argument("--preds", type=Path, required=True)
    ap.add_argument("--data-dir", type=Path, required=True)
    ap.add_argument("--report", type=Path, default=None)
    args = ap.parse_args()
    world = get_world_data(args.data_dir)
    service = WorldTranslatorV3Service(world_index=GroundedWorldIndex(world))
    rows = [json.loads(line) for line in args.preds.read_text(encoding="utf-8").splitlines() if line.strip()]
    passed, report = evaluate_v31(rows, service)
    text = json.dumps(report, ensure_ascii=False, indent=2)
    print(text)
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(text, encoding="utf-8")
    return 0 if passed else 2


if __name__ == "__main__":
    raise SystemExit(main())
