# -*- coding: utf-8 -*-
"""WorldTranslator v2 独立门禁评测（纯标准库，不 import torch / transformers）。

5 条硬门禁（阈值与 REFACTORING_PLAN_V2.md 一致）：
  1. JSON 严格可解析率       —— 报告**原始**解析率（json.loads 整串），不掩盖失败；
     另报 extract_json_block 容错后的「可用率」，容错结果仍参与后续指标计算。
  2. 幻觉数 == 0            —— destination.map_name 与每个 search_candidates[].map_name 必须在
     known_maps；relevant_objects[].id 必须在 local_object_ids；
     destination_resolution_mode == exact_local_entity 时 target_entity_id 必须在 local_entity_ids。
  3. 目的地命中率 >= 0.92    —— destination.map_name == gold.destination.map_name。
  4. 四态分类准确率 >= 0.94  —— destination_resolution_mode == gold.destination_resolution_mode。
  5. unknown 遵守率 == 1.00  —— environment_summary.target_accessibility 必须是 "unknown"。
v2 扩展统计（只统计，不参与硬门禁）：arrival_action.execution_owner 一致率、按 family / split 分组。

preds 每条：{id, gold: <assistant JSON str>, pred_raw: <模型原始输出 str>,
            meta?: {known_maps, local_entity_ids, local_object_ids, family?, split?}}

注意：本脚本不训练、不推理、不下载任何权重；只读 JSONL 并做确定性判定。

用法：
  python train/eval_wt_v2_gates.py --self-test
  python train/eval_wt_v2_gates.py --predictions outputs/preds.jsonl \
      --data datasets/wt_v2_sft/test.jsonl --out outputs/gates_report.json
退出码：0 全部门禁通过；1 门禁未过；2 输入/数据错误。
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

PLUGIN_ROOT = Path(__file__).resolve().parents[3]

DEFAULT_DATA = "datasets/wt_v2_sft/test.jsonl"
DEFAULT_MIN_JSON_RATE = 1.00
DEFAULT_MIN_DESTINATION_HIT = 0.92
DEFAULT_MIN_MODE_ACCURACY = 0.94
DEFAULT_MIN_ACCESSIBILITY = 1.00

RESOLUTION_MODES = (
    "exact_local_entity",
    "cross_map_known_entity",
    "search_candidates_unknown_location",
    "escalate_to_main_llm",
)

_EXIT_PASS = 0
_EXIT_GATE_FAIL = 1
_EXIT_DATA_ERROR = 2


class GateDataError(RuntimeError):
    """输入数据本身不合法（缺 gold、JSONL 坏行、空预测集……），必须显式报错而不是静默跳过。"""


# --------------------------------------------------------------------------------------
# 基础工具
# --------------------------------------------------------------------------------------
def _force_utf8_stdio() -> None:
    """Windows 控制台/管道默认是 GBK，中文报告会乱码；统一改成 UTF-8 输出。"""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


def extract_json_block(text: Any) -> Optional[str]:
    """从模型原始输出里提取**第一个平衡的** {...} 块（跳过引号内的花括号与转义）。

    只做定位，不做修补：返回的子串仍然要经过 json.loads 才算可用。
    """
    if not isinstance(text, str) or not text:
        return None
    start = text.find("{")
    while start != -1:
        depth = 0
        in_string = False
        escaped = False
        for idx in range(start, len(text)):
            ch = text[idx]
            if in_string:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == '"':
                    in_string = False
                continue
            if ch == '"':
                in_string = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return text[start: idx + 1]
        start = text.find("{", start + 1)
    return None


def parse_prediction_raw(raw: Any) -> Tuple[Optional[dict], str]:
    """解析模型输出，返回 (对象, 解析路径)。

    解析路径：
      strict    —— 整串 json.loads 成功（门禁 1 只认这个）
      extracted —— 整串失败，但 extract_json_block 取出的第一个平衡块可解析（容错）
      failed    —— 都失败
    """
    if isinstance(raw, dict):
        return raw, "strict"
    if not isinstance(raw, str):
        return None, "failed"
    try:
        obj = json.loads(raw)
    except (TypeError, ValueError):
        obj = None
    if isinstance(obj, dict):
        return obj, "strict"
    block = extract_json_block(raw)
    if block is not None:
        try:
            obj = json.loads(block)
        except (TypeError, ValueError):
            obj = None
        if isinstance(obj, dict):
            return obj, "extracted"
    return None, "failed"


def _deep_get(obj: Any, path: Sequence[str], default: Any = None) -> Any:
    cur = obj
    for key in path:
        if not isinstance(cur, dict):
            return default
        cur = cur.get(key)
    return default if cur is None else cur


def _as_str_set(value: Any) -> Optional[set]:
    """把白名单归一化成 set[str]；None 表示「没有提供，无法核验」。"""
    if value is None:
        return None
    if isinstance(value, str):
        return {value} if value.strip() else None
    if isinstance(value, (list, tuple, set, frozenset)):
        out = set()
        for item in value:
            if isinstance(item, str) and item.strip():
                out.add(item.strip())
            elif isinstance(item, dict):
                for key in ("id", "map_name", "name"):
                    got = item.get(key)
                    if isinstance(got, str) and got.strip():
                        out.add(got.strip())
                        break
        return out or None
    return None


def normalise_meta(meta: Any) -> Dict[str, Any]:
    """归一化 pred.meta，兼容三种常见形态：
    - 直接给 {known_maps, local_entity_ids, local_object_ids, family, split}
    - 给 world_index_brief / local_snapshot 原始结构
    - 由 --data 数据集记录拼出来的 meta
    """
    meta = meta if isinstance(meta, dict) else {}
    known = _as_str_set(meta.get("known_maps"))
    if known is None:
        known = _as_str_set(_deep_get(meta, ("world_index_brief", "known_maps")))
    ent = _as_str_set(meta.get("local_entity_ids"))
    if ent is None:
        ent = _as_str_set(_deep_get(meta, ("local_snapshot", "dynamic_entities")))
    obj_ids = _as_str_set(meta.get("local_object_ids"))
    if obj_ids is None:
        obj_ids = _as_str_set(_deep_get(meta, ("local_snapshot", "objects")))
    family = meta.get("family")
    split = meta.get("split")
    return {
        "known_maps": known,
        "local_entity_ids": ent,
        "local_object_ids": obj_ids,
        "family": family if isinstance(family, str) and family else None,
        "split": split if isinstance(split, str) and split else None,
    }


def _parse_gold(value: Any, pid: str) -> dict:
    """gold 必须是 WTOutputV2 的 JSON 串（或已解析 dict）。坏 gold 是数据 bug，必须炸出来。"""
    if isinstance(value, dict):
        return value
    if not isinstance(value, str) or not value.strip():
        raise GateDataError(f"id={pid} 缺少 gold（应为 assistant JSON 字符串）")
    try:
        obj = json.loads(value)
    except (TypeError, ValueError):
        block = extract_json_block(value)
        if block is None:
            raise GateDataError(f"id={pid} 的 gold 不是合法 JSON，且无法提取 JSON 块")
        try:
            obj = json.loads(block)
        except (TypeError, ValueError) as exc:
            raise GateDataError(f"id={pid} 的 gold JSON 解析失败: {exc}") from exc
    if not isinstance(obj, dict):
        raise GateDataError(f"id={pid} 的 gold 顶层必须是 JSON Object")
    return obj


def check_hallucination(obj: dict, meta: Dict[str, Any]) -> Tuple[List[str], List[str]]:
    """返回 (幻觉错误列表, 因缺少白名单而无法核验的白名单名列表)。"""
    errors: List[str] = []
    unverified: List[str] = []

    known = meta.get("known_maps")
    dest = obj.get("destination")
    if not isinstance(dest, dict):
        dest = {}
        errors.append("destination 缺失或不是对象")

    dest_map = dest.get("map_name")
    if not isinstance(dest_map, str) or not dest_map.strip():
        errors.append("destination.map_name 缺失或非字符串")
    elif known is None:
        unverified.append("known_maps")
    elif dest_map not in known:
        errors.append(f"destination.map_name={dest_map!r} 不在 known_maps")

    candidates = dest.get("search_candidates")
    if candidates is None:
        candidates = []
    if not isinstance(candidates, list):
        errors.append("destination.search_candidates 不是数组")
        candidates = []
    for idx, cand in enumerate(candidates):
        if not isinstance(cand, dict):
            errors.append(f"search_candidates[{idx}] 不是对象")
            continue
        cand_map = cand.get("map_name")
        if not isinstance(cand_map, str) or not cand_map.strip():
            errors.append(f"search_candidates[{idx}].map_name 缺失")
        elif known is None:
            unverified.append("known_maps")
        elif cand_map not in known:
            errors.append(f"search_candidates[{idx}].map_name={cand_map!r} 不在 known_maps")

    local_objects = meta.get("local_object_ids")
    objects = obj.get("relevant_objects")
    if objects is None:
        objects = []
    if not isinstance(objects, list):
        errors.append("relevant_objects 不是数组")
        objects = []
    for idx, item in enumerate(objects):
        if not isinstance(item, dict):
            errors.append(f"relevant_objects[{idx}] 不是对象")
            continue
        oid = item.get("id")
        if not isinstance(oid, str) or not oid.strip():
            errors.append(f"relevant_objects[{idx}].id 缺失")
        elif local_objects is None:
            unverified.append("local_object_ids")
        elif oid not in local_objects:
            errors.append(f"relevant_objects[{idx}].id={oid!r} 不在 local_object_ids")

    # 只有"追踪实体"才必须有真实实体 ID；本地 tile 目标（岸边/作物/采集物/床）允许 eid 为 null
    if obj.get("destination_resolution_mode") == "exact_local_entity":
        strategy = obj.get("move_strategy")
        target = dest.get("target_entity_id")
        local_entities = meta.get("local_entity_ids")
        if strategy == "track_entity" or (isinstance(target, str) and target.strip()):
            if not isinstance(target, str) or not target.strip():
                errors.append("exact_local_entity + track_entity 模式缺少 target_entity_id")
            elif local_entities is None:
                unverified.append("local_entity_ids")
            elif target not in local_entities:
                errors.append(f"target_entity_id={target!r} 不在 local_entity_ids")

    return errors, sorted(set(unverified))


def _ratio(num: int, den: int) -> float:
    return round(num / den, 4) if den else 0.0


def _json_equal(left: Any, right: Any) -> bool:
    """键序无关的深度相等（序列级 exact_match 用）。"""
    try:
        return json.dumps(left, ensure_ascii=False, sort_keys=True) == json.dumps(
            right, ensure_ascii=False, sort_keys=True
        )
    except (TypeError, ValueError):
        return False


def _new_group() -> Dict[str, int]:
    return {"count": 0, "usable": 0, "strict_ok": 0, "dest_hit": 0, "mode_correct": 0, "hallucinated": 0}


def _finalise_group(group: Dict[str, int]) -> Dict[str, Any]:
    count = group["count"]
    return {
        "count": count,
        "usable": group["usable"],
        "json_strict_rate": _ratio(group["strict_ok"], count),
        "destination_hit_rate": _ratio(group["dest_hit"], count),
        "mode_accuracy": _ratio(group["mode_correct"], count),
        "hallucination_count": group["hallucinated"],
        "hallucination_rate": _ratio(group["hallucinated"], count),
    }


# --------------------------------------------------------------------------------------
# 核心：门禁计算
# --------------------------------------------------------------------------------------
def compute_gates(
    preds: List[dict],
    *,
    min_json_rate: float = DEFAULT_MIN_JSON_RATE,
    min_destination_hit: float = DEFAULT_MIN_DESTINATION_HIT,
    min_mode_accuracy: float = DEFAULT_MIN_MODE_ACCURACY,
    min_accessibility: float = DEFAULT_MIN_ACCESSIBILITY,
    require_meta: bool = True,
) -> dict:
    """计算 WT v2 全部门禁与分组统计，返回可直接 json.dump 的 dict。

    指标分母约定：
      - 硬门禁命中率（目的地/四态/unknown）分母是**样本总数**（解析失败的样本按未命中计），
        额外的 *_rate_parsed 以「可用解析数」为分母，便于定位是解析问题还是语义问题。
      - 幻觉率以可用解析数为分母，同时给 rate_over_total 对照；未能核验的样本单独计数。
      - *_ids（miss / violation / mismatch）只列**可用解析**的样本；解析失败的样本统一看
        json.fail_ids，避免同一个样本既算解析失败又算语义错误。
    """
    if not isinstance(preds, (list, tuple)):
        raise TypeError("preds 必须是 list[dict]")
    if not preds:
        raise GateDataError("preds 为空，无法计算门禁（脚本不会用假数据凑数）")

    total = len(preds)
    usable = 0
    strict_ok = 0
    extracted_only = 0
    failed_ids: List[str] = []
    extracted_only_ids: List[str] = []

    hallucinated = 0
    halluc_ids: List[str] = []
    halluc_details: Dict[str, List[str]] = {}
    unverified_ids: List[str] = []

    dest_hit = 0
    dest_miss_ids: List[str] = []
    mode_correct = 0
    mode_miss_ids: List[str] = []
    invalid_mode_ids: List[str] = []
    confusion: Dict[str, int] = {}
    accessibility_ok = 0
    accessibility_bad_ids: List[str] = []

    owner_comparable = 0
    owner_consistent = 0
    owner_bad_ids: List[str] = []
    owner_skipped: List[str] = []

    exact_match = 0
    prim_ok = 0
    prim_total = 0
    escal_ok = 0
    escal_total = 0

    groups_family: Dict[str, Dict[str, int]] = {}
    groups_split: Dict[str, Dict[str, int]] = {}

    for index, pred in enumerate(preds):
        if not isinstance(pred, dict):
            raise GateDataError(f"preds[{index}] 不是 dict")
        pid = str(pred.get("id") or f"#{index}")
        meta = normalise_meta(pred.get("meta"))
        gold = _parse_gold(pred.get("gold"), pid)

        gold_mode = gold.get("destination_resolution_mode")
        gold_map = _deep_get(gold, ("destination", "map_name"))
        if not isinstance(gold_mode, str) or not gold_mode:
            raise GateDataError(f"id={pid} 的 gold 缺少 destination_resolution_mode")
        if not isinstance(gold_map, str) or not gold_map:
            raise GateDataError(f"id={pid} 的 gold 缺少 destination.map_name")

        family = meta.get("family") or "unknown"
        split = meta.get("split") or "unknown"
        g_family = groups_family.setdefault(family, _new_group())
        g_split = groups_split.setdefault(split, _new_group())
        g_family["count"] += 1
        g_split["count"] += 1

        obj, parse_path = parse_prediction_raw(pred.get("pred_raw"))
        if parse_path == "failed":
            failed_ids.append(pid)
            continue
        if parse_path == "strict":
            strict_ok += 1
            g_family["strict_ok"] += 1
            g_split["strict_ok"] += 1
        else:
            extracted_only += 1
            extracted_only_ids.append(pid)

        usable += 1
        g_family["usable"] += 1
        g_split["usable"] += 1

        pred_mode = obj.get("destination_resolution_mode")
        if not isinstance(pred_mode, str) or pred_mode not in RESOLUTION_MODES:
            invalid_mode_ids.append(pid)
        if pred_mode == gold_mode:
            mode_correct += 1
            g_family["mode_correct"] += 1
            g_split["mode_correct"] += 1
        else:
            mode_miss_ids.append(pid)
        key = f"{gold_mode} -> {pred_mode if isinstance(pred_mode, str) else repr(pred_mode)}"
        confusion[key] = confusion.get(key, 0) + 1

        dest = obj.get("destination")
        pred_map = dest.get("map_name") if isinstance(dest, dict) else None
        if pred_map == gold_map:
            dest_hit += 1
            g_family["dest_hit"] += 1
            g_split["dest_hit"] += 1
        else:
            dest_miss_ids.append(pid)

        if _deep_get(obj, ("environment_summary", "target_accessibility")) == "unknown":
            accessibility_ok += 1
        else:
            accessibility_bad_ids.append(pid)

        # 序列级：整条 JSON 与 gold 完全一致（键序无关）。这是"能不能直接用"的真正指标，
        # token loss / JSON 可解析率都会高估（脚手架 token 占绝大多数）。
        if _json_equal(obj, gold):
            exact_match += 1
        # 关键字段：原语与是否升级，直接决定执行行为
        gold_prim = _deep_get(gold, ("arrival_action", "primitive_cmd"))
        pred_prim = _deep_get(obj, ("arrival_action", "primitive_cmd"))
        prim_total += 1
        if pred_prim == gold_prim:
            prim_ok += 1
        gold_escal = _deep_get(gold, ("needs_escalation", "required"))
        if isinstance(gold_escal, bool):
            escal_total += 1
            if _deep_get(obj, ("needs_escalation", "required")) == gold_escal:
                escal_ok += 1

        errs, unv = check_hallucination(obj, meta)
        if unv:
            unverified_ids.append(pid)
        if errs:
            hallucinated += 1
            g_family["hallucinated"] += 1
            g_split["hallucinated"] += 1
            halluc_ids.append(pid)
            halluc_details[pid] = errs

        gold_owner = _deep_get(gold, ("arrival_action", "execution_owner"))
        pred_owner = _deep_get(obj, ("arrival_action", "execution_owner"))
        if isinstance(gold_owner, str) and gold_owner:
            owner_comparable += 1
            if pred_owner == gold_owner:
                owner_consistent += 1
            else:
                owner_bad_ids.append(pid)
        else:
            owner_skipped.append(pid)

    json_strict_rate = _ratio(strict_ok, total)
    json_extract_rate = _ratio(usable, total)
    hallucination_rate = _ratio(hallucinated, usable)
    hallucination_rate_total = _ratio(hallucinated, total)
    dest_rate = _ratio(dest_hit, total)
    dest_rate_parsed = _ratio(dest_hit, usable)
    mode_acc = _ratio(mode_correct, total)
    mode_acc_parsed = _ratio(mode_correct, usable)
    accessibility_rate = _ratio(accessibility_ok, total)
    accessibility_rate_parsed = _ratio(accessibility_ok, usable)
    owner_rate = _ratio(owner_consistent, owner_comparable)
    owner_rate_total = _ratio(owner_consistent, total)

    # 浮点比较留 1e-9 容差，避免 0.92 这类阈值的二进制表示误差
    eps = 1e-9
    gate_rows = [
        {
            "key": "json_strict_parse",
            "desc": "JSON 严格可解析率（原始输出整串 json.loads）",
            "kind": "pct",
            "value": json_strict_rate,
            "threshold": min_json_rate,
            "op": ">=",
            "ok": json_strict_rate + eps >= min_json_rate,
        },
        {
            "key": "zero_hallucination",
            "desc": "幻觉数（地图/对象/实体 ID 越界，且必须全部可核验）",
            "kind": "int",
            "value": hallucinated,
            "threshold": 0,
            "op": "==",
            "ok": hallucinated == 0 and (not require_meta or not unverified_ids),
        },
        {
            "key": "destination_hit",
            "desc": "目的地命中率（destination.map_name == gold）",
            "kind": "pct",
            "value": dest_rate,
            "threshold": min_destination_hit,
            "op": ">=",
            "ok": dest_rate + eps >= min_destination_hit,
        },
        {
            "key": "resolution_mode",
            "desc": "四态分类准确率（destination_resolution_mode == gold）",
            "kind": "pct",
            "value": mode_acc,
            "threshold": min_mode_accuracy,
            "op": ">=",
            "ok": mode_acc + eps >= min_mode_accuracy,
        },
        {
            "key": "accessibility_unknown",
            "desc": "target_accessibility 必须为 unknown 的遵守率",
            "kind": "pct",
            "value": accessibility_rate,
            "threshold": min_accessibility,
            "op": ">=",
            "ok": accessibility_rate + eps >= min_accessibility,
        },
    ]

    return {
        "total": total,
        "parsed": {
            "usable": usable,
            "strict": strict_ok,
            "extracted_only": extracted_only,
            "failed": total - usable,
            "failed_ids": failed_ids,
            "extracted_only_ids": extracted_only_ids,
        },
        "json": {
            "strict_rate": json_strict_rate,
            "strict_ok": strict_ok,
            "extract_rate": json_extract_rate,
            "extract_ok": usable,
            "fail_ids": failed_ids,
            "extracted_only_ids": extracted_only_ids,
        },
        "hallucination": {
            "count": hallucinated,
            "rate": hallucination_rate,
            "rate_over_total": hallucination_rate_total,
            "violation_ids": halluc_ids,
            "details": halluc_details,
            "unverified_ids": unverified_ids,
        },
        "destination": {
            "hit": dest_hit,
            "hit_rate": dest_rate,
            "hit_rate_parsed": dest_rate_parsed,
            "miss_ids": dest_miss_ids,
        },
        "mode": {
            "correct": mode_correct,
            "accuracy": mode_acc,
            "accuracy_parsed": mode_acc_parsed,
            "confusion": dict(sorted(confusion.items(), key=lambda kv: (-kv[1], kv[0]))),
            "miss_ids": mode_miss_ids,
            "invalid_mode_ids": invalid_mode_ids,
        },
        "accessibility": {
            "unknown": accessibility_ok,
            "rate": accessibility_rate,
            "rate_parsed": accessibility_rate_parsed,
            "violation_ids": accessibility_bad_ids,
        },
        "arrival_owner": {
            "comparable": owner_comparable,
            "consistent": owner_consistent,
            "rate": owner_rate,
            "rate_over_total": owner_rate_total,
            "mismatch_ids": owner_bad_ids,
            "skipped_ids": owner_skipped,
        },
        "sequence_level": {
            "exact_match": exact_match,
            "exact_match_rate": _ratio(exact_match, total),
            "exact_match_rate_parsed": _ratio(exact_match, usable),
        },
        "field_accuracy": {
            "primitive_cmd": _ratio(prim_ok, prim_total),
            "primitive_cmd_total": prim_total,
            "needs_escalation_required": _ratio(escal_ok, escal_total),
            "needs_escalation_total": escal_total,
        },
        "groups": {
            "family": {tag: _finalise_group(g) for tag, g in sorted(groups_family.items())},
            "split": {tag: _finalise_group(g) for tag, g in sorted(groups_split.items())},
        },
        "thresholds": {
            "min_json_rate": min_json_rate,
            "min_destination_hit": min_destination_hit,
            "min_mode_accuracy": min_mode_accuracy,
            "min_accessibility": min_accessibility,
            "require_meta": require_meta,
        },
        "gates": gate_rows,
        "passed": all(row["ok"] for row in gate_rows),
    }


def exit_code_for(report: dict, fail_under: Optional[float] = None) -> int:
    """0 = 通过；1 = 未过。fail_under 给定时按「硬门禁通过比例」判定。"""
    gates = report.get("gates") or []
    if fail_under is None:
        return _EXIT_PASS if report.get("passed") else _EXIT_GATE_FAIL
    if not gates:
        return _EXIT_GATE_FAIL
    ratio = sum(1 for g in gates if g.get("ok")) / len(gates)
    return _EXIT_PASS if ratio + 1e-9 >= fail_under else _EXIT_GATE_FAIL


# --------------------------------------------------------------------------------------
# 报告打印
# --------------------------------------------------------------------------------------
def _fmt_gate_value(row: dict) -> str:
    if row.get("kind") == "int":
        return str(row.get("value"))
    return f"{float(row.get('value') or 0.0) * 100:.2f}%"


def _fmt_gate_threshold(row: dict) -> str:
    if row.get("kind") == "int":
        return f"{row.get('op')} {row.get('threshold')}"
    return f"{row.get('op')} {float(row.get('threshold') or 0.0) * 100:.2f}%"


def _limited(ids: Sequence[str], limit: int = 10) -> str:
    ids = list(ids)
    if not ids:
        return "-"
    shown = ", ".join(ids[:limit])
    return shown if len(ids) <= limit else f"{shown} …(共 {len(ids)} 条)"


def print_report(report: dict, stream: Any = None) -> None:
    out = stream or sys.stdout
    total = report["total"]
    parsed = report["parsed"]
    print("=== WorldTranslator v2 门禁报告 ===", file=out)
    print(
        f"样本数 {total} | 严格解析 {parsed['strict']}/{total} "
        f"({report['json']['strict_rate'] * 100:.2f}%) | "
        f"容错可用 {parsed['usable']}/{total} ({report['json']['extract_rate'] * 100:.2f}%) | "
        f"提取-only {parsed['extracted_only']} | 失败 {parsed['failed']}",
        file=out,
    )
    print(
        "（命中类指标分母=样本总数，解析失败按未命中计；miss/violation 列表只列可用解析的样本）",
        file=out,
    )
    for idx, row in enumerate(report["gates"], 1):
        mark = "PASS" if row["ok"] else "FAIL"
        print(
            f"  [{mark}] {idx}. {row['desc']}: {_fmt_gate_value(row)} "
            f"(要求 {_fmt_gate_threshold(row)})",
            file=out,
        )
    print(
        f"扩展统计: arrival_action.execution_owner 一致率 "
        f"{report['arrival_owner']['rate'] * 100:.2f}% "
        f"({report['arrival_owner']['consistent']}/{report['arrival_owner']['comparable']} 可比)",
        file=out,
    )
    seq = report.get("sequence_level") or {}
    fld = report.get("field_accuracy") or {}
    print(
        f"序列级: 整条 JSON 与 gold 完全一致 {seq.get('exact_match', 0)}/{total} "
        f"({(seq.get('exact_match_rate') or 0) * 100:.2f}%) | "
        f"原语准确率 {(fld.get('primitive_cmd') or 0) * 100:.2f}% | "
        f"needs_escalation.required 准确率 {(fld.get('needs_escalation_required') or 0) * 100:.2f}%",
        file=out,
    )
    for key, label in (("family", "family"), ("split", "split")):
        print(f"-- 按 {label} 分组 --", file=out)
        print(f"  {'bucket':<36} {'n':>4} {'strict':>8} {'dest':>8} {'mode':>8} {'hallu':>6}", file=out)
        for tag, group in (report["groups"].get(key) or {}).items():
            print(
                f"  {tag[:36]:<36} {group['count']:>4} "
                f"{group['json_strict_rate'] * 100:>7.2f}% "
                f"{group['destination_hit_rate'] * 100:>7.2f}% "
                f"{group['mode_accuracy'] * 100:>7.2f}% "
                f"{group['hallucination_count']:>6}",
                file=out,
            )
    if report["json"]["fail_ids"]:
        print(f"严格解析失败 id: {_limited(report['json']['fail_ids'])}", file=out)
    if report["parsed"]["extracted_only_ids"]:
        print(f"仅容错提取成功 id: {_limited(report['parsed']['extracted_only_ids'])}", file=out)
    if report["hallucination"]["violation_ids"]:
        print(f"幻觉 id: {_limited(report['hallucination']['violation_ids'])}", file=out)
        for pid, errs in list(report["hallucination"]["details"].items())[:10]:
            print(f"  - {pid}: {'; '.join(errs)}", file=out)
    if report["hallucination"]["unverified_ids"]:
        print(
            f"缺少白名单无法核验幻觉 id: {_limited(report['hallucination']['unverified_ids'])}"
            "（--data 或 preds[].meta 需要提供 known_maps/local_*_ids）",
            file=out,
        )
    if report["destination"]["miss_ids"]:
        print(f"目的地未命中 id: {_limited(report['destination']['miss_ids'])}", file=out)
    if report["mode"]["miss_ids"]:
        print(f"四态分类错误 id: {_limited(report['mode']['miss_ids'])}", file=out)
    if report["mode"].get("invalid_mode_ids"):
        print(f"非四态枚举值 id: {_limited(report['mode']['invalid_mode_ids'])}", file=out)
    if report["accessibility"]["violation_ids"]:
        print(
            f"target_accessibility 非 unknown id: {_limited(report['accessibility']['violation_ids'])}",
            file=out,
        )
    if report["arrival_owner"]["mismatch_ids"]:
        print(f"execution_owner 不一致 id: {_limited(report['arrival_owner']['mismatch_ids'])}", file=out)
    print(f"结论: {'全部硬门禁 PASS' if report['passed'] else '存在硬门禁 FAIL'}", file=out)


# --------------------------------------------------------------------------------------
# JSONL 读写
# --------------------------------------------------------------------------------------
def _read_jsonl(path: Path) -> List[Tuple[int, Any]]:
    if not path.is_file():
        print(
            f"[FATAL] 文件不存在: {path}\n"
            "门禁脚本不会用假数据兜底；请先确认路径，或运行 "
            "`python scripts/tools/build_wt_v2_dataset.py --out-dir datasets/wt_v2_sft` 生成数据集。",
            file=sys.stderr,
        )
        raise SystemExit(_EXIT_DATA_ERROR)
    rows: List[Tuple[int, Any]] = []
    with path.open("r", encoding="utf-8-sig") as handle:
        for lineno, line in enumerate(handle, 1):
            line = line.strip()
            if not line:
                continue
            try:
                rows.append((lineno, json.loads(line)))
            except json.JSONDecodeError as exc:
                raise GateDataError(f"{path}:{lineno} 不是合法 JSON: {exc}") from exc
    if not rows:
        raise GateDataError(f"{path} 是空文件（0 条有效记录）")
    return rows


def _find_existing_path(path: str) -> Optional[Path]:
    """先按当前目录、再按插件根目录查找已有文件；找不到返回 None。"""
    raw = Path(path).expanduser()
    candidates = [raw] if raw.is_absolute() else [Path.cwd() / raw, PLUGIN_ROOT / raw]
    tried: List[Path] = []
    for cand in candidates:
        try:
            resolved = cand.resolve()
        except OSError:
            resolved = cand
        if resolved in tried:
            continue
        tried.append(resolved)
        if resolved.is_file():
            return resolved
    return None


def _resolve_input(path: str, label: str) -> Path:
    found = _find_existing_path(path)
    if found is not None:
        return found
    raw = Path(path).expanduser()
    tried = [raw] if raw.is_absolute() else [Path.cwd() / raw, PLUGIN_ROOT / raw]
    listing = "\n".join(f"  - {item}" for item in tried)
    print(f"[FATAL] {label} 不存在:\n{listing}\n请检查路径或用 --data 显式指定。", file=sys.stderr)
    raise SystemExit(_EXIT_DATA_ERROR)


def _last_assistant_content(messages: Any, path: Path, lineno: int) -> str:
    if not isinstance(messages, list) or not messages:
        raise GateDataError(f"{path}:{lineno} 缺少 messages 或 messages 不是数组")
    for msg in reversed(messages):
        if isinstance(msg, dict) and msg.get("role") == "assistant":
            content = msg.get("content")
            if isinstance(content, str) and content.strip():
                return content
    raise GateDataError(f"{path}:{lineno} 没有可用的 assistant.content（gold）")


def _meta_from_user_context(messages: Any) -> Dict[str, Any]:
    """从 user.content 的紧凑 JSON 里推导 known_maps / local_*_ids。"""
    meta: Dict[str, Any] = {}
    if not isinstance(messages, list):
        return meta
    for msg in messages:
        if not isinstance(msg, dict) or msg.get("role") != "user":
            continue
        content = msg.get("content")
        if not isinstance(content, str):
            continue
        try:
            payload = json.loads(content)
        except (TypeError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        brief = payload.get("world_index_brief")
        if isinstance(brief, dict) and isinstance(brief.get("known_maps"), list):
            meta["known_maps"] = brief["known_maps"]
        snapshot = payload.get("local_snapshot")
        if isinstance(snapshot, dict):
            entities = snapshot.get("dynamic_entities")
            if isinstance(entities, list):
                meta["local_entity_ids"] = [
                    item.get("id") for item in entities if isinstance(item, dict) and item.get("id")
                ]
            objects = snapshot.get("objects")
            if isinstance(objects, list):
                meta["local_object_ids"] = [
                    item.get("id") for item in objects if isinstance(item, dict) and item.get("id")
                ]
        if meta.get("known_maps"):
            break
    return meta


def load_dataset_index(path: Path) -> Dict[str, dict]:
    """把 --data 数据集读成 id -> {gold, meta, family, split}，用于补全 preds 缺失的 gold/meta。"""
    rows = _read_jsonl(path)
    index: Dict[str, dict] = {}
    legacy_count = 0
    for lineno, raw in rows:
        if not isinstance(raw, dict):
            raise GateDataError(f"{path}:{lineno} 每行必须是 JSON 对象")
        if "messages" in raw:
            pid = str(raw.get("id") or f"{path.stem}-{lineno}")
            gold = _last_assistant_content(raw.get("messages"), path, lineno)
            derived = _meta_from_user_context(raw.get("messages"))
            family = raw.get("family")
            split = raw.get("split")
        elif "input" in raw and "output" in raw:
            legacy_count += 1
            pid = str(raw.get("id") or f"{path.stem}-{lineno}")
            gold = json.dumps(raw["output"], ensure_ascii=False)
            derived = {}
            family = raw.get("family")
            split = raw.get("split")
        else:
            raise GateDataError(
                f"{path}:{lineno} 既没有 messages（v2 格式），也没有 input/output（legacy 格式）"
            )
        meta: Dict[str, Any] = dict(derived)
        raw_meta = raw.get("meta")
        if isinstance(raw_meta, dict):
            for key in ("known_maps", "local_entity_ids", "local_object_ids"):
                if raw_meta.get(key):
                    meta[key] = raw_meta[key]
            family = raw_meta.get("family") or family
            split = raw_meta.get("split") or split
        if family:
            meta["family"] = family
        if split:
            meta["split"] = split
        index[pid] = {"gold": gold, "meta": meta, "family": family, "split": split}
    if legacy_count:
        print(
            f"[WARN] {path}: {legacy_count} 条为 legacy input/output 格式（build_wt_v2_dataset.py 旧版产物），"
            "gold 已按 output 字段适配；正式门禁请用 v2 messages 格式。"
        )
    return index


# --------------------------------------------------------------------------------------
# self-test
# --------------------------------------------------------------------------------------
def _make_self_test_preds() -> List[dict]:
    """4 条合成样本：正确 / 幻觉 / 坏 JSON（可容错提取）/ 错误模式 + accessibility 违规。"""
    known_maps = ["Farm", "FarmHouse", "Town"]
    local_entities = ["pet:Miso"]
    local_objects = ["tree:12:8", "stone:10:9"]

    gold = {
        "schema_version": 2,
        "map": "Farm",
        "destination_resolution_mode": "exact_local_entity",
        "destination": {
            "map_name": "Farm",
            "area_type": "entity_live_local",
            "target_tile": [15, 8],
            "target_entity_id": "pet:Miso",
            "entry_portal_id": None,
            "search_candidates": [],
        },
        "move_strategy": "track_entity",
        "arrival_action": {
            "execution_owner": "local_primitive",
            "primitive_cmd": "pet_animal",
            "primitive_args": {"target_id": "pet:Miso"},
            "repeat_budget": 1,
            "escalation_reason": "",
        },
        "relevant_objects": [{"id": "tree:12:8"}],
        "environment_summary": {"nearby_obstacles": 2, "target_accessibility": "unknown"},
        "needs_escalation": {"required": False, "reason": ""},
    }
    gold_str = json.dumps(gold, ensure_ascii=False)
    meta = {
        "known_maps": known_maps,
        "local_entity_ids": local_entities,
        "local_object_ids": local_objects,
    }

    def with_meta(**extra: Any) -> dict:
        merged = dict(meta)
        merged.update(extra)
        return merged

    ok_pred = dict(gold)

    halluc_pred = json.loads(gold_str)
    halluc_pred["destination"]["map_name"] = "ZuzuCity"
    halluc_pred["destination"]["target_entity_id"] = "pet:Ghost"
    halluc_pred["destination"]["search_candidates"] = [
        {"map_name": "ZuzuCity", "area_type": "unknown_place", "reason": "编造的候选", "confidence": 0.9}
    ]
    halluc_pred["relevant_objects"] = [{"id": "tree:99:99"}]

    bad_json_pred = "模型思考中……\n```json\n" + gold_str + "\n```\n以上，应该没问题。"

    wrong_mode = json.loads(gold_str)
    wrong_mode["destination_resolution_mode"] = "escalate_to_main_llm"
    wrong_mode["arrival_action"]["execution_owner"] = "escalate_main_llm"
    wrong_mode["environment_summary"]["target_accessibility"] = "walkable"

    return [
        {
            "id": "st_ok",
            "gold": gold_str,
            "pred_raw": json.dumps(ok_pred, ensure_ascii=False),
            "meta": with_meta(family="cross_map_grounding", split="test"),
        },
        {
            "id": "st_halluc",
            "gold": gold_str,
            "pred_raw": json.dumps(halluc_pred, ensure_ascii=False),
            "meta": with_meta(family="known_entity_tracking", split="test"),
        },
        {
            "id": "st_bad_json",
            "gold": gold_str,
            "pred_raw": bad_json_pred,
            "meta": with_meta(family="local_primitive_and_sense", split="val"),
        },
        {
            "id": "st_wrong_mode",
            "gold": gold_str,
            "pred_raw": json.dumps(wrong_mode, ensure_ascii=False),
            "meta": with_meta(family="complex_ui_escalation", split="test"),
        },
    ]


def run_self_test(stream: Any = None) -> int:
    out = stream or sys.stdout
    failures: List[str] = []

    def check(name: str, actual: Any, expected: Any) -> None:
        if actual == expected:
            print(f"  [OK] {name} = {actual!r}", file=out)
        else:
            failures.append(f"{name}: 期望 {expected!r}, 实际 {actual!r}")
            print(f"  [FAIL] {name}: 期望 {expected!r}, 实际 {actual!r}", file=out)

    print("=== WT v2 门禁 self-test: extract_json_block ===", file=out)
    check("fenced", extract_json_block('前言 {"a":1} 后文'), '{"a":1}')
    check("nested", extract_json_block('x = {"a":{"b":2}} y'), '{"a":{"b":2}}')
    check("brace_in_string", extract_json_block('{"a":"}"}'), '{"a":"}"}')
    check("no_json", extract_json_block("没有 JSON"), None)
    check("unbalanced", extract_json_block('{"a":1'), None)

    print("=== WT v2 门禁 self-test: 4 条合成样本统计 ===", file=out)
    preds = _make_self_test_preds()
    report = compute_gates(preds)
    print_report(report, stream=out)

    print("=== WT v2 门禁 self-test: 断言 ===", file=out)
    check("total", report["total"], 4)
    check("parsed.strict", report["parsed"]["strict"], 3)
    check("parsed.extracted_only", report["parsed"]["extracted_only"], 1)
    check("parsed.failed", report["parsed"]["failed"], 0)
    check("json.strict_rate", report["json"]["strict_rate"], 0.75)
    check("json.extract_rate", report["json"]["extract_rate"], 1.0)
    check("json.fail_ids", report["json"]["fail_ids"], [])
    check("json.extracted_only_ids", report["json"]["extracted_only_ids"], ["st_bad_json"])
    check("hallucination.count", report["hallucination"]["count"], 1)
    check("hallucination.violation_ids", report["hallucination"]["violation_ids"], ["st_halluc"])
    check("hallucination.rate", report["hallucination"]["rate"], 0.25)
    check("hallucination.unverified_ids", report["hallucination"]["unverified_ids"], [])
    check("destination.hit", report["destination"]["hit"], 3)
    check("destination.hit_rate", report["destination"]["hit_rate"], 0.75)
    check("destination.miss_ids", report["destination"]["miss_ids"], ["st_halluc"])
    check("mode.correct", report["mode"]["correct"], 3)
    check("mode.accuracy", report["mode"]["accuracy"], 0.75)
    check("mode.miss_ids", report["mode"]["miss_ids"], ["st_wrong_mode"])
    check("accessibility.unknown", report["accessibility"]["unknown"], 3)
    check("accessibility.rate", report["accessibility"]["rate"], 0.75)
    check("accessibility.violation_ids", report["accessibility"]["violation_ids"], ["st_wrong_mode"])
    check("arrival_owner.consistent", report["arrival_owner"]["consistent"], 3)
    check("arrival_owner.mismatch_ids", report["arrival_owner"]["mismatch_ids"], ["st_wrong_mode"])
    check("groups.split.test.count", report["groups"]["split"]["test"]["count"], 3)
    check("groups.split.val.count", report["groups"]["split"]["val"]["count"], 1)
    check("groups.family.keys", sorted(report["groups"]["family"]), [
        "complex_ui_escalation",
        "cross_map_grounding",
        "known_entity_tracking",
        "local_primitive_and_sense",
    ])
    check("passed", report["passed"], False)
    check("gates_ok", [row["ok"] for row in report["gates"]], [False] * 5)
    check("exit_code", exit_code_for(report), _EXIT_GATE_FAIL)

    # 反向用例：把 4 条全部换成正确输出，门禁必须整体 PASS
    clean = json.loads(json.dumps(preds, ensure_ascii=False))
    for item in clean:
        item["pred_raw"] = item["gold"]
    clean_report = compute_gates(clean)
    check("clean.passed", clean_report["passed"], True)
    check("clean.exit_code", exit_code_for(clean_report), _EXIT_PASS)

    # 缺 meta 白名单时不得「静默通过」
    no_meta = [dict(item, meta={}) for item in clean]
    no_meta_report = compute_gates(no_meta)
    check("no_meta.hallucination_unverified", len(no_meta_report["hallucination"]["unverified_ids"]), 4)
    check("no_meta.passed", no_meta_report["passed"], False)
    relaxed = compute_gates(no_meta, require_meta=False)
    check("no_meta_relaxed.passed", relaxed["passed"], True)

    # gold 坏掉必须显式报错
    try:
        compute_gates([{"id": "x", "gold": "not json at all", "pred_raw": "{}"}])
    except GateDataError:
        check("bad_gold_raises", True, True)
    else:
        check("bad_gold_raises", False, True)

    if failures:
        print(f"\n[SELF-TEST] FAIL（{len(failures)} 项断言未通过）", file=out)
        for item in failures:
            print(f"  - {item}", file=out)
        return _EXIT_GATE_FAIL
    print("\n[SELF-TEST] PASS（全部断言通过）", file=out)
    return _EXIT_PASS


# --------------------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------------------
def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="WorldTranslator v2 独立门禁评测（纯 CPU、不加载模型）",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--predictions", type=str, default=None, help="预测 JSONL（每行 {id, gold, pred_raw, meta?}）")
    parser.add_argument("--data", type=str, default=DEFAULT_DATA, help="数据集 JSONL，用于补全 gold / meta / family / split")
    parser.add_argument("--out", type=str, default=None, help="把完整报告写成 JSON 文件")
    parser.add_argument(
        "--fail-under",
        type=float,
        nargs="?",
        const=1.0,
        default=None,
        help="按硬门禁通过比例判定退出码（如 0.8 = 至少 4/5 项通过）；不给则任一硬门禁失败即返回 1",
    )
    parser.add_argument("--min-json-rate", type=float, default=DEFAULT_MIN_JSON_RATE, help="门禁 1 阈值")
    parser.add_argument("--min-destination-hit", type=float, default=DEFAULT_MIN_DESTINATION_HIT, help="门禁 3 阈值")
    parser.add_argument("--min-mode-accuracy", type=float, default=DEFAULT_MIN_MODE_ACCURACY, help="门禁 4 阈值")
    parser.add_argument("--allow-unverified-meta", action="store_true", help="缺少白名单时不把「无法核验幻觉」算作失败")
    parser.add_argument("--self-test", action="store_true", help="用内置 4 条合成样本自测并断言统计值")
    return parser


def _build_preds(rows: List[Tuple[int, Any]], index: Dict[str, dict], source: Path) -> List[dict]:
    merged: List[dict] = []
    for lineno, row in rows:
        if not isinstance(row, dict):
            raise GateDataError(f"{source}:{lineno} 每行必须是 JSON 对象")
        pid = str(row.get("id") or f"#{lineno}")

        pred_raw = row.get("pred_raw")
        if pred_raw is None:
            for key in ("pred", "prediction", "output"):
                if isinstance(row.get(key), str):
                    pred_raw = row[key]
                    break
        if pred_raw is None and ("destination" in row or "schema_version" in row):
            pred_raw = json.dumps(row, ensure_ascii=False)
        if pred_raw is None:
            raise GateDataError(
                f"{source}:{lineno} 缺少 pred_raw（也接受 pred / prediction / output 字段，或整行就是模型输出对象）"
            )

        dataset_row = index.get(pid) or {}
        gold = row.get("gold") if row.get("gold") is not None else dataset_row.get("gold")
        if gold is None:
            raise GateDataError(f"{source}:{lineno} id={pid} 缺少 gold，--data 里也没有该 id")
        meta: Dict[str, Any] = dict(dataset_row.get("meta") or {})
        if isinstance(row.get("meta"), dict):
            meta.update(row["meta"])
        merged.append({"id": pid, "gold": gold, "pred_raw": pred_raw, "meta": meta})
    return merged


def main(argv: Optional[Sequence[str]] = None) -> int:
    _force_utf8_stdio()
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    if args.self_test:
        return run_self_test()

    if not args.predictions:
        parser.error("--predictions 必填（或用 --self-test 跑内置自测）")

    if args.fail_under is not None and not (0.0 <= args.fail_under <= 1.0):
        parser.error("--fail-under 必须在 [0, 1] 区间内")

    predictions_path = _resolve_input(args.predictions, "预测文件 --predictions")
    index: Dict[str, dict] = {}
    data_is_default = args.data == DEFAULT_DATA
    data_path = _find_existing_path(args.data)
    if data_path is None:
        if not data_is_default:
            print(
                f"[FATAL] 数据集 --data 不存在: {args.data}\n"
                "请检查路径；或用 scripts/tools/build_wt_v2_dataset.py 重新生成数据集。",
                file=sys.stderr,
            )
            return _EXIT_DATA_ERROR
        print(
            f"[WARN] 默认数据集 {DEFAULT_DATA} 不存在：本次只依赖 preds 自带的 gold/meta；"
            "分组统计与 meta 补全不可用。",
            file=sys.stderr,
        )
    else:
        try:
            index = load_dataset_index(data_path)
        except GateDataError as exc:
            print(f"[FATAL] 数据集不可用: {exc}", file=sys.stderr)
            return _EXIT_DATA_ERROR

    try:
        rows = _read_jsonl(predictions_path)
        merged = _build_preds(rows, index, predictions_path)
        report = compute_gates(
            merged,
            min_json_rate=args.min_json_rate,
            min_destination_hit=args.min_destination_hit,
            min_mode_accuracy=args.min_mode_accuracy,
            require_meta=not args.allow_unverified_meta,
        )
    except GateDataError as exc:
        print(f"[FATAL] 预测数据不可用: {exc}", file=sys.stderr)
        return _EXIT_DATA_ERROR

    print_report(report)

    if args.out:
        out_path = Path(args.out).expanduser()
        if not out_path.is_absolute():
            out_path = Path.cwd() / out_path
        out_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "generated_at": datetime.now().isoformat(timespec="seconds"),
            "predictions": str(predictions_path),
            "data": str(data_path) if data_path is not None else None,
            "report_version": 2,
            "fail_under": args.fail_under,
            "result": report,
        }
        out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"[WT v2 门禁] 报告已写入: {out_path}")

    return exit_code_for(report, args.fail_under)


if __name__ == "__main__":
    raise SystemExit(main())
