# -*- coding: utf-8 -*-
"""WorldTranslator v2 真 QLoRA 训练 / 推理 / 门禁一体化脚本（云端 GPU 专用）。

硬约束（本脚本刻意**不**做 CPU 训练或假数据兜底）：
  1. 4bit QLoRA：bitsandbytes nf4 + double quant，compute dtype bf16；
  2. LoRA 只挂 q_proj / k_proj / v_proj / o_proj / gate_proj / up_proj / down_proj；
  3. 强制 use_kernels=False（transformers 5.x 与 4.4x 双兼容），并设置环境变量 USE_KERNELS=0；
  4. assistant-only loss：用 chat template 渲染后只对 assistant 段计 loss，
     不依赖 trl.SFTTrainer（transformers 5.x 下 trl 往往不可用），用纯 transformers.Trainer 实现；
  5. ForceSaveCallback：每次 save_steps 都强制 save_model + save_state，并校验 adapter 真的落盘；
  6. 训练结束保存 adapter + tokenizer 后立刻跑一次 eval_wt_v2_gates 门禁。

数据格式（scripts/tools/build_wt_v2_dataset.py 产出，JSONL 每行）：
  {"id", "family", "scenario_id", "split",
   "messages": [{"role": "system"...}, {"role": "user"...}, {"role": "assistant"...}],
   "expected": {"destination_map", "resolution_mode", "primitive", "escalate"},
   "meta": {...}}
  assistant.content 是 WTOutputV2 的 JSON 字符串。

常用命令：
  # 真训练（云端 4090）
  python train/train_wt_v2_lora.py --data datasets/wt_v2_sft/train.jsonl \
      --val-data datasets/wt_v2_sft/val.jsonl --out checkpoints/wt_v2_lora --epochs 1

  # 只推理 + 门禁（不训练）
  python train/train_wt_v2_lora.py --eval-only --data datasets/wt_v2_sft/test.jsonl \
      --out checkpoints/wt_v2_lora --predictions outputs/preds.jsonl
"""
from __future__ import annotations

import argparse
import importlib
import inspect
import json
import math
import os
import random
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------------------
# 环境变量必须在 import torch/transformers 之前设置
# --------------------------------------------------------------------------------------
os.environ["USE_KERNELS"] = "0"  # 禁止 transformers 走 kernels-community/rotary 远程 kernel
os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")
os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")
os.environ.setdefault("PYTORCH_CUDA_ALLOC_CONF", "expandable_segments:True")

PLUGIN_ROOT = Path(__file__).resolve().parents[3]
TRAIN_DIR = Path(__file__).resolve().parents[1] / "common"

DEFAULT_BASE_MODEL = "Qwen/Qwen3-1.7B"
DEFAULT_DATA = "datasets/wt_v2_sft/train.jsonl"
DEFAULT_VAL_DATA = "datasets/wt_v2_sft/val.jsonl"
DEFAULT_OUT = "checkpoints/wt_v2_lora"
DEFAULT_PREDICTIONS = "checkpoints/wt_v2_lora/predictions.jsonl"

TARGET_MODULES: Tuple[str, ...] = (
    "q_proj",
    "k_proj",
    "v_proj",
    "o_proj",
    "gate_proj",
    "up_proj",
    "down_proj",
)

IGNORE_INDEX = -100


# --------------------------------------------------------------------------------------
# 通用小工具
# --------------------------------------------------------------------------------------
def force_utf8_stdio() -> None:
    """Windows 控制台/管道默认是 GBK，中文报告会乱码；统一改成 UTF-8 输出。"""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


def _resolve_existing(path: str, label: str, hint: str) -> Path:
    """定位输入文件：先按当前目录，再按插件根目录；找不到就明确报错退出（绝不用假数据）。"""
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
    listing = "\n".join(f"  - {item}" for item in tried)
    print(f"[FATAL] {label} 不存在:\n{listing}\n修复: {hint}", file=sys.stderr)
    raise SystemExit(2)


def _resolve_output(path: str) -> Path:
    raw = Path(path).expanduser()
    return raw if raw.is_absolute() else (Path.cwd() / raw)


def load_gate_module():
    """以同目录模块方式加载 eval_wt_v2_gates（纯标准库，不引入额外依赖）。"""
    if str(TRAIN_DIR) not in sys.path:
        sys.path.insert(0, str(TRAIN_DIR))
    return importlib.import_module("eval_wt_v2_gates")


def write_jsonl(path: Path, rows: Sequence[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")


# --------------------------------------------------------------------------------------
# 数据读取（严格校验，缺文件/坏行直接报错退出）
# --------------------------------------------------------------------------------------
class DatasetFormatError(RuntimeError):
    pass


def _read_jsonl_rows(path: Path) -> List[Tuple[int, Any]]:
    rows: List[Tuple[int, Any]] = []
    with path.open("r", encoding="utf-8-sig") as handle:
        for lineno, line in enumerate(handle, 1):
            line = line.strip()
            if not line:
                continue
            try:
                rows.append((lineno, json.loads(line)))
            except json.JSONDecodeError as exc:
                raise DatasetFormatError(f"{path}:{lineno} 不是合法 JSON: {exc}") from exc
    if not rows:
        raise DatasetFormatError(
            f"{path} 是空文件（0 条样本）。请先运行 scripts/tools/build_wt_v2_dataset.py 生成数据集。"
        )
    return rows


def _try_json_obj(text: Any) -> Optional[dict]:
    if not isinstance(text, str):
        return None
    try:
        obj = json.loads(text)
    except (TypeError, ValueError):
        return None
    return obj if isinstance(obj, dict) else None


def _derive_meta(meta: Dict[str, Any], user_payload: Optional[dict]) -> Dict[str, Any]:
    """补齐门禁需要的白名单：known_maps / local_entity_ids / local_object_ids。"""
    out = dict(meta)
    if not isinstance(user_payload, dict):
        return out
    brief = user_payload.get("world_index_brief")
    if not out.get("known_maps") and isinstance(brief, dict) and isinstance(brief.get("known_maps"), list):
        out["known_maps"] = brief["known_maps"]
    snapshot = user_payload.get("local_snapshot")
    if isinstance(snapshot, dict):
        if not out.get("local_entity_ids"):
            entities = snapshot.get("dynamic_entities")
            if isinstance(entities, list):
                out["local_entity_ids"] = [
                    item.get("id") for item in entities if isinstance(item, dict) and item.get("id")
                ]
        if not out.get("local_object_ids"):
            objects = snapshot.get("objects")
            if isinstance(objects, list):
                out["local_object_ids"] = [
                    item.get("id") for item in objects if isinstance(item, dict) and item.get("id")
                ]
    return out


def _normalise_messages(raw_messages: Any, path: Path, lineno: int) -> List[Dict[str, str]]:
    if not isinstance(raw_messages, list) or not raw_messages:
        raise DatasetFormatError(f"{path}:{lineno} 缺少 messages 或 messages 不是非空数组")
    messages: List[Dict[str, str]] = []
    for index, message in enumerate(raw_messages):
        if not isinstance(message, dict):
            raise DatasetFormatError(f"{path}:{lineno} messages[{index}] 不是对象")
        role = message.get("role")
        content = message.get("content")
        if role not in ("system", "user", "assistant"):
            raise DatasetFormatError(f"{path}:{lineno} messages[{index}].role 非法: {role!r}")
        if not isinstance(content, str) or not content.strip():
            raise DatasetFormatError(f"{path}:{lineno} messages[{index}].content 为空或不是字符串")
        messages.append({"role": role, "content": content})
    if not any(item["role"] == "assistant" for item in messages):
        raise DatasetFormatError(f"{path}:{lineno} 至少需要一条 assistant 消息作为训练标签")
    return messages


def _shuffle_json_keys(text: str, seed: str) -> str:
    """把 JSON 对象的顶层键顺序按 seed 打乱（JSON 键序无语义）。

    目的：固定 schema 下模型容易靠"第几个字段"记忆模板；打乱键序能逼它按内容定位字段，
    这是 NVIDIA 结构化输出实践里"多样性是最有效手段"在我们单 schema 场景的等价做法。
    """
    obj = _try_json_obj(text)
    if not isinstance(obj, dict) or len(obj) < 2:
        return text
    keys = list(obj.keys())
    rng = random.Random(f"shuffle:{seed}")
    rng.shuffle(keys)
    return json.dumps({k: obj[k] for k in keys}, ensure_ascii=False, separators=(",", ":"))


def _normalise_record(raw: dict, path: Path, lineno: int) -> Dict[str, Any]:
    messages = _normalise_messages(raw.get("messages"), path, lineno)
    record_id = str(raw.get("id") or f"{path.stem}-{lineno}")
    if os.environ.get("WT_SHUFFLE_KEYS", "") == "1":
        messages = [
            {**m, "content": _shuffle_json_keys(m["content"], f"{record_id}:{i}")}
            if m.get("role") == "assistant" else m
            for i, m in enumerate(messages)
        ]
    user_payload = None
    for item in messages:
        if item["role"] == "user":
            user_payload = _try_json_obj(item["content"])
            if user_payload is not None:
                break
    raw_meta = raw.get("meta") if isinstance(raw.get("meta"), dict) else {}
    meta = _derive_meta(dict(raw_meta), user_payload)
    family = raw.get("family") or raw_meta.get("family") or "unknown"
    split = raw.get("split") or raw_meta.get("split") or "unknown"
    expected = raw.get("expected") if isinstance(raw.get("expected"), dict) else {}
    return {
        "id": record_id,
        "family": str(family),
        "split": str(split),
        "scenario_id": str(raw.get("scenario_id") or ""),
        "messages": messages,
        "expected": expected,
        "meta": meta,
        "format": "v2",
    }


def _adapt_legacy_record(raw: dict, path: Path, lineno: int) -> Dict[str, Any]:
    """兼容 build_wt_v2_dataset.py 旧版 {"input","output"} 记录（真实数据，不是假数据）。"""
    wt_input = raw.get("input")
    wt_output = raw.get("output")
    if not isinstance(wt_input, dict) or not isinstance(wt_output, dict):
        raise DatasetFormatError(f"{path}:{lineno} legacy 记录的 input/output 必须是对象")
    messages = [
        {"role": "user", "content": json.dumps(wt_input, ensure_ascii=False)},
        {"role": "assistant", "content": json.dumps(wt_output, ensure_ascii=False)},
    ]
    meta = _derive_meta({}, wt_input)
    return {
        "id": str(raw.get("id") or f"legacy-{path.stem}-{lineno}"),
        "family": str(raw.get("family") or "unknown"),
        "split": str(raw.get("split") or "unknown"),
        "scenario_id": str(raw.get("scenario_id") or ""),
        "messages": messages,
        "expected": {},
        "meta": meta,
        "format": "legacy",
    }


def load_records(path: Path, limit: int = 0) -> List[Dict[str, Any]]:
    """读取数据集并做格式校验；limit>0 时只取前 N 条（仅供本地小样本自测）。"""
    rows = _read_jsonl_rows(path)
    records: List[Dict[str, Any]] = []
    legacy_count = 0
    for lineno, raw in rows:
        if not isinstance(raw, dict):
            raise DatasetFormatError(f"{path}:{lineno} 每行必须是 JSON 对象")
        if "messages" in raw:
            records.append(_normalise_record(raw, path, lineno))
        elif "input" in raw and "output" in raw:
            legacy_count += 1
            records.append(_adapt_legacy_record(raw, path, lineno))
        else:
            raise DatasetFormatError(
                f"{path}:{lineno} 既没有 messages（v2 格式），也没有 input/output（legacy 格式）；"
                "请用 scripts/tools/build_wt_v2_dataset.py 重新生成。"
            )
        if limit and len(records) >= limit:
            break
    if legacy_count:
        print(
            f"[WARN] {path}: {legacy_count} 条是 legacy input/output 格式（旧版 build_wt_v2_dataset.py 产物），"
            "已按真实数据适配；正式训练请使用 v2 messages 格式。",
            file=sys.stderr,
        )
    return records


def last_assistant_content(record: Dict[str, Any]) -> str:
    for message in reversed(record["messages"]):
        if message["role"] == "assistant":
            return message["content"]
    raise DatasetFormatError(f"{record['id']} 没有 assistant 消息")


# --------------------------------------------------------------------------------------
# assistant-only loss 编码（transformers 4.4x / 5.x 双兼容）
# --------------------------------------------------------------------------------------
def _encode_text(tokenizer: Any, text: str) -> List[int]:
    """把文本编码成 token id 列表，兼容 4.4x 与 5.x 的不同 tokenizer 返回形态。"""
    encoded = tokenizer(text, add_special_tokens=False, return_attention_mask=False)
    ids = encoded["input_ids"]
    if isinstance(ids, (list, tuple)) and ids and isinstance(ids[0], (list, tuple)):
        ids = ids[0]
    return [int(item) for item in ids]


def _render_chat(tokenizer: Any, messages: Sequence[dict], *, add_generation_prompt: bool) -> str:
    """渲染 chat template；Qwen3 模板显式关闭 thinking，保证训练与推理都是纯 JSON 输出。"""
    extra: Dict[str, Any] = {}
    template = getattr(tokenizer, "chat_template", None)
    if isinstance(template, str) and "enable_thinking" in template:
        extra["enable_thinking"] = False
    return tokenizer.apply_chat_template(
        list(messages),
        tokenize=False,
        add_generation_prompt=add_generation_prompt,
        **extra,
    )


def _common_prefix_len(left: Sequence[int], right: Sequence[int]) -> int:
    limit = min(len(left), len(right))
    for index in range(limit):
        if left[index] != right[index]:
            return index
    return limit


def require_chat_template(tokenizer: Any, model_name: str) -> None:
    if not getattr(tokenizer, "chat_template", None):
        raise SystemExit(
            f"[FATAL] {model_name} 的 tokenizer 没有 chat_template，无法做 assistant-only loss 渲染。\n"
            "修复: 换用官方 Qwen3 tokenizer（自带 ChatML 模板），或显式设置 tokenizer.chat_template。"
        )


CRITICAL_KEYS = (
    "destination_resolution_mode",
    "exact_local_entity",
    "cross_map_known_entity",
    "search_candidates_unknown_location",
    "escalate_to_main_llm",
    "destination",
    "map_name",
    "move_strategy",
    "primitive_cmd",
    "execution_owner",
    "needs_escalation",
    "required",
    "target_tile",
    "semantic_intent",
    "arrival_action",
    "cross_map_then_act",
    "move_to_tile",
    "track_entity",
)
CRITICAL_WEIGHT = 3.0
# 脚手架不要压太狠：Thimble(2026) 的受控对照实验里"给语法强制 token 降权"反而掉 12 分，
# 所以这里用 3:1 而不是 10:1，只把梯度重心从样板移到关键字段，不把样板信号抹掉。
SCAFFOLD_WEIGHT = 1.0


def _critical_token_ids(tokenizer: Any) -> set:
    """关键字段/枚举的 token id 集合（含前置空格的 BPE 变体）。

    用于给"决定行为的那几个词"加权，而不是让脚手架（花括号、固定键、逗号）主导 loss。
    """
    ids = set()
    for text in CRITICAL_KEYS:
        for variant in (text, " " + text, '"' + text, '"' + text + '"'):
            try:
                for tid in _encode_text(tokenizer, variant):
                    ids.add(int(tid))
            except Exception:  # noqa: BLE001
                continue
    return ids


def encode_record(
    record: Dict[str, Any],
    tokenizer: Any,
    max_length: int,
    stats: Dict[str, int],
    critical_ids: Optional[set] = None,
) -> Tuple[List[int], List[int], List[float]]:
    """渲染整段对话并只保留 assistant 段作为标签。

    做法（与 trl assistant_only_loss 等价，但不依赖 trl）：
      1. 用 add_generation_prompt=False 渲染整通对话并 tokenize；
      2. 对每条 assistant 消息，分别渲染「到上一条为止 + generation prompt」与「到本条为止」，
         取它们与整段 token 的**最长公共前缀**作为该 assistant 段在 token 空间的边界；
      3. 非 assistant 段标签置 -100，attention/labels 都不含模板里的 role 标记；
      4. 传入 critical_ids 时额外返回每个 token 的 loss 权重（关键字段高权重、脚手架低权重）。
    """
    messages = record["messages"]
    for index, message in enumerate(messages):
        if message.get("role") == "assistant" and not str(message.get("content") or "").strip():
            raise DatasetFormatError(f"{record['id']}: 第 {index} 条 assistant 内容为空，不能作为监督标签")
    full_text = _render_chat(tokenizer, messages, add_generation_prompt=False)
    input_ids = _encode_text(tokenizer, full_text)
    labels = [IGNORE_INDEX] * len(input_ids)

    spans: List[Tuple[int, int]] = []
    for index, message in enumerate(messages):
        if message["role"] != "assistant":
            continue
        if index == 0:
            start = 0
        else:
            prompt_ids = _encode_text(
                tokenizer,
                _render_chat(tokenizer, messages[:index], add_generation_prompt=True),
            )
            start = _common_prefix_len(input_ids, prompt_ids)
            if len(prompt_ids) - start > 2:
                stats["template_drift"] = stats.get("template_drift", 0) + 1
        end_ids = _encode_text(
            tokenizer,
            _render_chat(tokenizer, messages[: index + 1], add_generation_prompt=False),
        )
        end = _common_prefix_len(input_ids, end_ids)
        if end <= start:
            raise DatasetFormatError(
                f"{record['id']}: 无法定位第 {index} 条 assistant 消息的 token 区间 "
                f"(start={start}, end={end})，chat template 与 messages 不匹配"
            )
        # 模板的换行 token 偶尔会和 assistant 内容一起被合并，导致公共前缀把角色标记末尾的
        # 空白也算进监督段；这里向前跳过纯空白 token（内容本身以空白开头时不动，避免吃掉正文）。
        if not message["content"][:1].isspace():
            trimmed = start
            while trimmed < end:
                token_text = tokenizer.decode([input_ids[trimmed]], skip_special_tokens=False)
                if token_text and not token_text.strip():
                    trimmed += 1
                else:
                    break
            if trimmed < end:
                start = trimmed
        spans.append((start, end))
        for pos in range(start, end):
            labels[pos] = input_ids[pos]

    if not spans:
        raise DatasetFormatError(f"{record['id']}: 没有可监督的 assistant token")

    if len(input_ids) > max_length:
        stats["truncated"] = stats.get("truncated", 0) + 1
        if any(label != IGNORE_INDEX for label in labels[:max_length]):
            input_ids = input_ids[:max_length]
            labels = labels[:max_length]
        else:
            # assistant 段整体超出长度：保留尾部，避免截成「全 -100」的无效样本
            drop = len(input_ids) - max_length
            input_ids = input_ids[drop:]
            labels = labels[drop:]

    if not any(label != IGNORE_INDEX for label in labels):
        raise DatasetFormatError(
            f"{record['id']}: 截断到 max_length={max_length} 后没有任何 assistant 监督 token，"
            "请调大 --max-length 或检查样本长度"
        )
    stats["samples"] = stats.get("samples", 0) + 1
    if critical_ids is None:
        return input_ids, labels, []
    weights = [
        (CRITICAL_WEIGHT if int(tid) in critical_ids else SCAFFOLD_WEIGHT) if lab != IGNORE_INDEX else 0.0
        for tid, lab in zip(input_ids, labels)
    ]
    stats["weighted_samples"] = int(stats.get("weighted_samples", 0)) + 1
    return input_ids, labels, weights


def build_train_dataset(torch: Any, records: Sequence[Dict[str, Any]], tokenizer: Any, max_length: int,
                        field_weighting: bool = False) -> Any:
    class AssistantOnlyDataset(torch.utils.data.Dataset):
        def __init__(self) -> None:
            self.records = list(records)
            self.stats: Dict[str, int] = {"truncated": 0, "template_drift": 0, "samples": 0}
            self.critical_ids = _critical_token_ids(tokenizer) if field_weighting else None

        def __len__(self) -> int:
            return len(self.records)

        def __getitem__(self, index: int) -> Dict[str, List[int]]:
            input_ids, labels, weights = encode_record(
                self.records[index], tokenizer, max_length, self.stats, self.critical_ids
            )
            item: Dict[str, Any] = {"input_ids": input_ids, "labels": labels}
            if weights:
                item["weights"] = weights
            return item

    return AssistantOnlyDataset()


def build_collator(torch: Any, pad_token_id: int) -> Any:
    class PadToLongestCollator:
        def __init__(self) -> None:
            self.pad_token_id = int(pad_token_id)

        def __call__(self, features: Sequence[Dict[str, List[int]]]) -> Dict[str, Any]:
            longest = max(len(item["input_ids"]) for item in features)
            longest = ((longest + 7) // 8) * 8  # 8 的倍数，减少 padding 抖动
            batch_ids: List[List[int]] = []
            batch_mask: List[List[int]] = []
            batch_labels: List[List[int]] = []
            batch_weights: List[List[float]] = []
            has_weights = any(item.get("weights") for item in features)
            for item in features:
                length = len(item["input_ids"])
                pad = longest - length
                batch_ids.append(list(item["input_ids"]) + [self.pad_token_id] * pad)
                batch_mask.append([1] * length + [0] * pad)
                batch_labels.append(list(item["labels"]) + [IGNORE_INDEX] * pad)
                if has_weights:
                    w = list(item.get("weights") or [])
                    w = (w + [0.0] * length)[:length]
                    batch_weights.append(w + [0.0] * pad)
            out = {
                "input_ids": torch.tensor(batch_ids, dtype=torch.long),
                "attention_mask": torch.tensor(batch_mask, dtype=torch.long),
                "labels": torch.tensor(batch_labels, dtype=torch.long),
            }
            if has_weights:
                out["weights"] = torch.tensor(batch_weights, dtype=torch.float32)
            return out

    return PadToLongestCollator()


def build_generation_prompt(record: Dict[str, Any], tokenizer: Any, max_prompt_tokens: int) -> List[int]:
    messages = record["messages"]
    last = max(index for index, item in enumerate(messages) if item["role"] == "assistant")
    prompt_messages = messages[:last]
    if not prompt_messages:
        raise DatasetFormatError(f"{record['id']}: assistant 之前没有 system/user 消息，无法构造推理 prompt")
    text = _render_chat(tokenizer, prompt_messages, add_generation_prompt=True)
    ids = _encode_text(tokenizer, text)
    if max_prompt_tokens and len(ids) > max_prompt_tokens:
        ids = ids[-max_prompt_tokens:]
    return ids


# --------------------------------------------------------------------------------------
# 依赖 / 设备检查（缺失就给出可执行的修复提示，不 try 掉异常）
# --------------------------------------------------------------------------------------
def require_ml_stack() -> Dict[str, Any]:
    required = ["torch", "transformers", "peft", "bitsandbytes", "accelerate", "safetensors"]
    modules: Dict[str, Any] = {}
    missing: List[str] = []
    for name in required:
        try:
            modules[name] = importlib.import_module(name)
        except ImportError as exc:
            missing.append(f"  - {name}: {exc}")
    if missing:
        requirements = PLUGIN_ROOT / "requirements.txt"
        raise SystemExit(
            "[FATAL] 训练依赖缺失，已中止（不做静默降级）:\n"
            + "\n".join(missing)
            + "\n修复（在云端 GPU 机器上执行）:\n"
            f"  {sys.executable} -m pip install -r {requirements}\n"
            "  # 或最小集: pip install \"transformers>=4.44\" peft accelerate bitsandbytes safetensors torch\n"
            "说明: trl / datasets 不是必需依赖，本脚本用纯 transformers.Trainer + 自带 JSONL 读取。"
        )
    return modules


def require_cuda(torch: Any) -> Any:
    if not torch.cuda.is_available():
        raise SystemExit(
            "[FATAL] 未检测到可用 CUDA，4bit QLoRA 训练/推理已中止。\n"
            "本脚本不做 CPU 降级，也严禁在本机偷偷训练；请按 CLOUD_4090.md 上传到云端 4090。\n"
            "排查:\n"
            "  1) nvidia-smi 是否正常、驱动是否装了；\n"
            "  2) torch 是否 CUDA 版: python -c \"import torch; print(torch.version.cuda)\"；\n"
            "  3) CUDA 版重装: pip install --force-reinstall torch --index-url https://download.pytorch.org/whl/cu124"
        )
    device = torch.device("cuda", torch.cuda.current_device())
    props = torch.cuda.get_device_properties(device)
    vram_gib = props.total_memory / (1024 ** 3)
    print(f"[WT v2] GPU: {props.name} | 显存 {vram_gib:.1f} GiB | torch {torch.__version__}")
    if vram_gib < 6.0:
        raise SystemExit(
            f"[FATAL] 显存只有 {vram_gib:.1f} GiB，4bit QLoRA + max_length 2560 至少需要 6 GiB。\n"
            "修复: 换更大显存的 GPU，或临时降低 --batch-size / --max-length（仍不建议 < 6 GiB）。"
        )
    return device


# --------------------------------------------------------------------------------------
# 模型加载
# --------------------------------------------------------------------------------------
def _load_causal_lm(transformers: Any, base_model: str, kwargs: Dict[str, Any]) -> Any:
    """强制 use_kernels=False；transformers 4.4x 不认这个参数时退回不带参的调用。"""
    auto = transformers.AutoModelForCausalLM
    try:
        return auto.from_pretrained(base_model, use_kernels=False, **kwargs)
    except (TypeError, ValueError) as exc:
        print(
            f"[WT v2] 当前 transformers 不接受 use_kernels 参数（{type(exc).__name__}: {exc}），"
            "改为不带该参数加载；USE_KERNELS=0 环境变量仍然生效。",
            file=sys.stderr,
        )
        return auto.from_pretrained(base_model, **kwargs)


def load_model_and_tokenizer(
    args: argparse.Namespace,
    modules: Dict[str, Any],
    *,
    adapter_dir: Optional[Path] = None,
    for_training: bool,
) -> Tuple[Any, Any, Any]:
    torch = modules["torch"]
    transformers = modules["transformers"]
    peft = modules["peft"]
    device = require_cuda(torch)

    tokenizer_source = str(args.base_model)
    if adapter_dir is not None and (adapter_dir / "tokenizer_config.json").is_file():
        tokenizer_source = str(adapter_dir)
    tokenizer = transformers.AutoTokenizer.from_pretrained(tokenizer_source, trust_remote_code=True)
    if tokenizer.pad_token is None:
        if tokenizer.eos_token is None:
            raise SystemExit(
                f"[FATAL] {tokenizer_source} 的 tokenizer 既没有 pad_token 也没有 eos_token，无法 padding。"
            )
        tokenizer.pad_token = tokenizer.eos_token
    tokenizer.padding_side = "right"
    require_chat_template(tokenizer, tokenizer_source)

    if not torch.cuda.is_bf16_supported():
        print("[WARN] 当前 GPU 不支持 bf16，compute dtype 退化为 fp16。", file=sys.stderr)
    compute_dtype = torch.bfloat16 if torch.cuda.is_bf16_supported() else torch.float16

    quant_config = transformers.BitsAndBytesConfig(
        load_in_4bit=True,
        bnb_4bit_quant_type="nf4",
        bnb_4bit_use_double_quant=True,
        bnb_4bit_compute_dtype=compute_dtype,
    )
    load_kwargs: Dict[str, Any] = {
        "quantization_config": quant_config,
        "torch_dtype": compute_dtype,
        "device_map": {"": torch.cuda.current_device()},
        "trust_remote_code": True,
        "attn_implementation": "sdpa",
    }
    print(f"[WT v2] 加载基座 {args.base_model}（4bit nf4 + double quant, compute={compute_dtype}）...")
    model = _load_causal_lm(transformers, args.base_model, load_kwargs)
    model.config.use_cache = False

    if for_training:
        model = peft.prepare_model_for_kbit_training(
            model,
            use_gradient_checkpointing=True,
            gradient_checkpointing_kwargs={"use_reentrant": False},
        )
        lora_config = peft.LoraConfig(
            r=args.lora_r,
            lora_alpha=args.lora_alpha,
            lora_dropout=args.lora_dropout,
            bias="none",
            task_type="CAUSAL_LM",
            target_modules=list(TARGET_MODULES),
        )
        model = peft.get_peft_model(model, lora_config)
        attached = _lora_target_modules(model)
        if attached != set(TARGET_MODULES):
            raise SystemExit(
                "[FATAL] LoRA 挂载模块与硬约束不一致:\n"
                f"  期望: {sorted(TARGET_MODULES)}\n"
                f"  实际: {sorted(attached)}\n"
                "请确认基座是 Qwen3 系列（含 q/k/v/o/gate/up/down_proj），或检查 peft 版本。"
            )
        printable = getattr(model, "print_trainable_parameters", None)
        if callable(printable):
            printable()
        # 二次训练：以上一轮 adapter 为初值继续训。
        # 注意：不能再用 PeftModel.from_pretrained 包一层（会得到 base_model.model.base_model.model
        # 双重前缀，权重全部对不上、静默保持随机初始化）。这里按名映射直接灌进现有 LoRA 参数并校验。
        init_adapter = getattr(args, "init_adapter", None)
        if init_adapter:
            init_dir = Path(str(init_adapter))
            weight_file = init_dir / "adapter_model.safetensors"
            if not weight_file.exists():
                raise SystemExit(f"[FATAL] --init-adapter 目录里没有 adapter_model.safetensors: {init_dir}")
            try:
                from safetensors.torch import load_file as _load_safetensors
            except Exception as exc:  # noqa: BLE001
                raise SystemExit(f"[FATAL] 需要 safetensors 才能加载 adapter 初值: {exc}")
            sd = _load_safetensors(str(weight_file))
            target = dict(model.state_dict())
            mapped: Dict[str, Any] = {}
            for key, value in sd.items():
                candidates = [key]
                if "lora_A.weight" in key:
                    candidates.append(key.replace("lora_A.weight", "lora_A.default.weight"))
                if "lora_B.weight" in key:
                    candidates.append(key.replace("lora_B.weight", "lora_B.default.weight"))
                if ".default." in key:
                    candidates.append(key.replace(".default.", "."))
                for cand in candidates:
                    if cand in target and tuple(target[cand].shape) == tuple(value.shape):
                        mapped[cand] = value
                        break
            missing = [k for k in target if "lora_" in k and k not in mapped]
            if missing:
                raise SystemExit(
                    f"[FATAL] adapter 初值没对上 {len(missing)} 个 LoRA 张量（示例 {missing[:3]}），"
                    "拒绝在随机初始化上继续训练"
                )
            model.load_state_dict(mapped, strict=False)
            # 校验：至少第一个张量数值一致
            first = next(iter(mapped.items()))
            same = bool(torch.equal(model.state_dict()[first[0]].detach().cpu(), first[1].detach().cpu()))
            print(f"[WT v2] 已接管上一轮 adapter 权重：{len(mapped)} 个张量，首张量数值一致={same}")
            if not same:
                raise SystemExit("[FATAL] adapter 初值装载后数值不一致")
            printable2 = getattr(model, "print_trainable_parameters", None)
            if callable(printable2):
                printable2()
    elif adapter_dir is not None:
        print(f"[WT v2] 加载 LoRA adapter: {adapter_dir}")
        model = peft.PeftModel.from_pretrained(model, str(adapter_dir))
        model.config.use_cache = True

    model.eval() if not for_training else model.train()
    return model, tokenizer, device


def _lora_target_modules(model: Any) -> set:
    found = set()
    for name, _module in model.named_modules():
        if "lora_A" not in name:
            continue
        parts = name.split(".")
        try:
            position = parts.index("lora_A")
        except ValueError:
            continue
        if position >= 1:
            found.add(parts[position - 1])
    return found


# --------------------------------------------------------------------------------------
# ForceSaveCallback：保证每个 save_steps 的 adapter 真落盘
# --------------------------------------------------------------------------------------
def build_force_save_callback(transformers: Any) -> Any:
    class ForceSaveCallback(transformers.TrainerCallback):
        """Trainer 自身的 checkpoint 偶尔没落 adapter（历史 bug），这里每次 save 都强制补写并校验。"""

        def __init__(self) -> None:
            super().__init__()
            self.trainer = None
            self.saved_steps: List[int] = []

        def on_save(self, args: Any, state: Any, control: Any, **kwargs: Any) -> Any:
            trainer = self.trainer
            if trainer is None:
                raise RuntimeError("[ForceSave] 回调未绑定 trainer，无法强制落盘")
            step = int(state.global_step)
            checkpoint_dir = Path(args.output_dir) / f"checkpoint-{step}"
            checkpoint_dir.mkdir(parents=True, exist_ok=True)
            trainer.save_model(str(checkpoint_dir))
            # 注意: transformers 5.x 的 save_state() 只写 output_dir/trainer_state.json；
            # optimizer/scheduler/rng 由 _save_checkpoint 写进 checkpoint 目录（save_only_model=False 时）。
            trainer.save_state()
            processing = getattr(trainer, "processing_class", None) or getattr(trainer, "tokenizer", None)
            if processing is not None and hasattr(processing, "save_pretrained"):
                processing.save_pretrained(str(checkpoint_dir))
            weight_names = (
                "adapter_model.safetensors",
                "adapter_model.bin",
                "pytorch_model.bin",
                "model.safetensors",
            )
            weights = [name for name in weight_names if (checkpoint_dir / name).is_file()]
            if not weights:
                raise RuntimeError(
                    f"[ForceSave] checkpoint-{step} 落盘校验失败: {checkpoint_dir} 下没有 adapter 权重文件 "
                    f"（查过 {weight_names}）"
                )
            if not getattr(args, "save_only_model", False) and not (checkpoint_dir / "optimizer.pt").exists():
                print(
                    f"[WARN] checkpoint-{step} 缺少 optimizer.pt，--resume 可能无法完整续训。",
                    file=sys.stderr,
                )
            self.saved_steps.append(step)
            print(f"[ForceSave] step {step} 已强制落盘 -> {checkpoint_dir} ({weights[0]})")
            return control

    return ForceSaveCallback()


# --------------------------------------------------------------------------------------
# 训练
# --------------------------------------------------------------------------------------
def _filter_init_kwargs(cls: Any, kwargs: Dict[str, Any], label: str) -> Dict[str, Any]:
    """按目标类 __init__ 的真实签名剔除当前版本不认识的参数（4.4x / 5.x 兼容）。"""
    parameters = inspect.signature(cls.__init__).parameters
    if any(param.kind is inspect.Parameter.VAR_KEYWORD for param in parameters.values()):
        return dict(kwargs)
    accepted: Dict[str, Any] = {}
    for key, value in kwargs.items():
        if key in parameters:
            accepted[key] = value
        else:
            print(f"[WT v2] 当前版本 {label} 不支持参数 {key}，已跳过。", file=sys.stderr)
    return accepted


def build_training_arguments(
    transformers: Any,
    args: argparse.Namespace,
    torch: Any,
    use_bf16: bool,
    total_steps: int,
) -> Any:
    # 用绝对 warmup 步数而不是 warmup_ratio：transformers 5.x 已把 warmup_ratio 标记为废弃，
    # 而 warmup_steps 这个整数参数在 4.4x / 5.x 语义一致（5.x 里 <1 会被当成比例）。
    warmup_steps = max(1, int(round(total_steps * 0.08)))
    training_kwargs: Dict[str, Any] = {
        "output_dir": str(_resolve_output(args.out)),
        "num_train_epochs": args.epochs,
        "per_device_train_batch_size": args.batch_size,
        "gradient_accumulation_steps": args.grad_accum,
        "learning_rate": args.lr,
        "weight_decay": 0.05,
        "lr_scheduler_type": "cosine",
        "warmup_steps": warmup_steps,
        "logging_steps": 10,
        "save_strategy": "steps",
        "save_steps": args.save_steps,
        "save_total_limit": 3,
        "eval_strategy": "steps",
        "eval_steps": args.eval_steps,
        "bf16": use_bf16,
        "fp16": not use_bf16,
        "gradient_checkpointing": True,
        "gradient_checkpointing_kwargs": {"use_reentrant": False},
        "optim": "paged_adamw_8bit",
        "report_to": [],
        "remove_unused_columns": False,
        "dataloader_num_workers": 0,
        "load_best_model_at_end": False,
        "seed": args.seed,
        "data_seed": args.seed,
    }
    parameters = inspect.signature(transformers.TrainingArguments.__init__).parameters
    if "eval_strategy" not in parameters and "evaluation_strategy" in parameters:
        training_kwargs["evaluation_strategy"] = training_kwargs.pop("eval_strategy")
    training_kwargs = _filter_init_kwargs(transformers.TrainingArguments, training_kwargs, "TrainingArguments")
    return transformers.TrainingArguments(**training_kwargs)


def build_trainer(transformers: Any, field_weighting: bool = False, **kwargs: Any) -> Any:
    parameters = inspect.signature(transformers.Trainer.__init__).parameters
    tokenizer = kwargs.pop("tokenizer", None)
    if "processing_class" in parameters:
        kwargs["processing_class"] = tokenizer
    else:
        kwargs["tokenizer"] = tokenizer
    kwargs = _filter_init_kwargs(transformers.Trainer, kwargs, "Trainer")

    if not field_weighting:
        return transformers.Trainer(**kwargs)

    class WeightedLossTrainer(transformers.Trainer):
        """关键字段加权的 loss。

        默认 CE 把脚手架 token（花括号、固定键、逗号）和"决定行为的那几个词"同等对待，
        导致模型只要把格式背熟 loss 就很低；这里给关键字段/枚举 ×3、脚手架 ×0.3。
        """

        def compute_loss(self, model, inputs, return_outputs=False, **extra):  # noqa: D102
            import torch as _torch

            weights = inputs.pop("weights", None)
            labels = inputs["labels"]
            if weights is None:
                return super().compute_loss(model, inputs, return_outputs=return_outputs)
            # 自己算 loss：不能把整段 logits 复制一份（2560 长度会直接 3GB+）
            inputs.pop("labels", None)
            outputs = model(**inputs)
            logits = outputs.logits
            vocab = logits.size(-1)
            total = logits.new_zeros(())
            denom = logits.new_zeros(())
            chunk = 128
            # 位置对齐：logits[:, p] 预测 labels[:, p+1]
            length = max(0, labels.size(1) - 1)
            for start in range(0, length, chunk):
                stop = min(start + chunk, length)
                piece = logits[:, start:stop, :].float().reshape(-1, vocab)
                lbl = labels[:, start + 1:stop + 1].reshape(-1)
                wgt = weights[:, start + 1:stop + 1].reshape(-1)
                per = _torch.nn.functional.cross_entropy(
                    piece, lbl, ignore_index=IGNORE_INDEX, reduction="none"
                )
                mask = (lbl != IGNORE_INDEX).to(per.dtype)
                wmasked = wgt * mask
                total = total + (per * wmasked).sum()
                denom = denom + wmasked.sum()
            loss = total / denom.clamp(min=1e-6)
            return (loss, outputs) if return_outputs else loss

    return WeightedLossTrainer(**kwargs)


def latest_checkpoint(output_dir: Path) -> Optional[Path]:
    candidates = [
        item
        for item in output_dir.glob("checkpoint-*")
        if item.is_dir() and item.name.split("-")[-1].isdigit()
    ]
    if not candidates:
        return None
    return max(candidates, key=lambda item: int(item.name.split("-")[-1]))


def run_train(args: argparse.Namespace, modules: Dict[str, Any]) -> int:
    torch = modules["torch"]
    transformers = modules["transformers"]
    use_bf16 = bool(torch.cuda.is_bf16_supported())

    data_path = _resolve_existing(
        args.data,
        "训练集 --data",
        "python scripts/tools/build_wt_v2_dataset.py --out-dir datasets/wt_v2_sft",
    )
    val_path = _resolve_existing(
        args.val_data,
        "验证集 --val-data",
        "python scripts/tools/build_wt_v2_dataset.py --out-dir datasets/wt_v2_sft（或显式 --val-data）",
    )
    out_dir = _resolve_output(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)

    train_records = load_records(data_path, limit=args.max_samples)
    val_records = load_records(val_path, limit=args.max_val_samples)
    print(
        f"[WT v2] 训练样本 {len(train_records)} | 验证样本 {len(val_records)} | "
        f"effective batch = {args.batch_size} x {args.grad_accum} = {args.batch_size * args.grad_accum}"
    )
    steps_per_epoch = max(1, math.ceil(len(train_records) / max(1, args.batch_size * args.grad_accum)))
    total_steps = max(1, int(math.ceil(steps_per_epoch * float(args.epochs))))
    print(f"[WT v2] 预计训练步数 {total_steps}（每 epoch {steps_per_epoch} 步）")
    print(f"[WT v2] train={data_path}\n[WT v2] val  ={val_path}\n[WT v2] out  ={out_dir}")

    model, tokenizer, device = load_model_and_tokenizer(args, modules, for_training=True)
    weighted = bool(getattr(args, "field_weighting", False))
    train_dataset = build_train_dataset(torch, train_records, tokenizer, args.max_length, field_weighting=weighted)
    eval_dataset = build_train_dataset(torch, val_records, tokenizer, args.max_length, field_weighting=weighted)
    if weighted:
        print("[WT v2] 关键字段加权已开启：关键字段/枚举 ×3，脚手架 ×0.3")
    collator = build_collator(torch, tokenizer.pad_token_id)

    training_args = build_training_arguments(transformers, args, torch, use_bf16, total_steps)
    force_save = build_force_save_callback(transformers)
    trainer = build_trainer(
        transformers,
        field_weighting=weighted,
        model=model,
        args=training_args,
        train_dataset=train_dataset,
        eval_dataset=eval_dataset,
        data_collator=collator,
        tokenizer=tokenizer,
        callbacks=[force_save],
    )
    force_save.trainer = trainer

    resume_path = latest_checkpoint(out_dir) if args.resume else None
    if args.resume:
        if resume_path is None:
            print(f"[WARN] --resume 指定了，但 {out_dir} 下没有 checkpoint-*，将从头开始训练。", file=sys.stderr)
        else:
            print(f"[WT v2] 从 checkpoint 续训: {resume_path}")
    started = time.time()
    trainer.train(resume_from_checkpoint=str(resume_path) if resume_path else None)
    elapsed = time.time() - started

    # 训练结束：adapter + tokenizer 落到 out 根目录
    trainer.save_model(str(out_dir))
    tokenizer.save_pretrained(str(out_dir))
    trainer.save_state()
    print(f"[WT v2] 训练完成，用时 {elapsed / 60:.1f} min；adapter/tokenizer 已保存到 {out_dir}")
    print(
        f"[WT v2] 编码统计: 样本 {train_dataset.stats.get('samples', 0)}, "
        f"截断 {train_dataset.stats.get('truncated', 0)}, "
        f"模板边界漂移 {train_dataset.stats.get('template_drift', 0)}, "
        f"ForceSave 次数 {len(force_save.saved_steps)}"
    )

    gate_summary: Optional[dict] = None
    exit_code = 0
    if not args.skip_final_gates:
        limit = args.gate_samples
        predict_records = load_records(val_path, limit=limit) if limit else val_records
        predictions_path = (
            _resolve_output(args.predictions) if args.predictions else out_dir / "predictions_val.jsonl"
        )
        rows = run_predictions(args, modules, model, tokenizer, predict_records, predictions_path, device)
        report, exit_code = evaluate_predictions(rows, predictions_path)
        gate_summary = {
            "passed": report["passed"],
            "total": report["total"],
            "gates": [{"key": row["key"], "ok": row["ok"], "value": row["value"]} for row in report["gates"]],
            "predictions": str(predictions_path),
        }

    meta_path = out_dir / "wt_v2_train_meta.json"
    meta_path.write_text(
        json.dumps(
            {
                "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "base_model": args.base_model,
                "train_data": str(data_path),
                "val_data": str(val_path),
                "out": str(out_dir),
                "epochs": args.epochs,
                "lr": args.lr,
                "batch_size": args.batch_size,
                "grad_accum": args.grad_accum,
                "max_length": args.max_length,
                "save_steps": args.save_steps,
                "eval_steps": args.eval_steps,
                "seed": args.seed,
                "lora_r": args.lora_r,
                "lora_alpha": args.lora_alpha,
                "lora_dropout": args.lora_dropout,
                "lora_targets": list(TARGET_MODULES),
                "use_kernels": False,
                "elapsed_seconds": round(elapsed, 1),
                "force_saved_steps": force_save.saved_steps,
                "train_stats": dict(train_dataset.stats),
                "gates": gate_summary,
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    print(f"[WT v2] 训练元信息已写入: {meta_path}")
    if args.skip_final_gates:
        print("[WARN] --skip-final-gates 已开启：本次没有跑门禁，不许直接接真机。", file=sys.stderr)
    return exit_code


# --------------------------------------------------------------------------------------
# 推理 + 门禁
# --------------------------------------------------------------------------------------
def run_predictions(
    args: argparse.Namespace,
    modules: Dict[str, Any],
    model: Any,
    tokenizer: Any,
    records: Sequence[Dict[str, Any]],
    predictions_path: Path,
    device: Any,
) -> List[dict]:
    torch = modules["torch"]
    model.eval()
    rows: List[dict] = []
    total = len(records)
    if total == 0:
        raise SystemExit("[FATAL] 待推理样本为 0，检查 --data / --gate-samples")
    print(f"[WT v2] 开始推理 {total} 条 -> {predictions_path}")
    started = time.time()
    for index, record in enumerate(records, 1):
        prompt_ids = build_generation_prompt(record, tokenizer, args.max_length)
        with torch.inference_mode():
            input_ids = torch.tensor([prompt_ids], dtype=torch.long, device=device)
            output = model.generate(
                input_ids=input_ids,
                attention_mask=torch.ones_like(input_ids),
                max_new_tokens=args.max_new_tokens,
                do_sample=False,
                num_beams=1,
                pad_token_id=tokenizer.pad_token_id,
                eos_token_id=tokenizer.eos_token_id,
            )
        new_tokens = output[0][input_ids.shape[-1]:]
        pred_raw = tokenizer.decode(new_tokens, skip_special_tokens=True)
        meta = dict(record.get("meta") or {})
        meta.setdefault("family", record.get("family"))
        meta.setdefault("split", record.get("split"))
        rows.append(
            {
                "id": record["id"],
                "gold": last_assistant_content(record),
                "pred_raw": pred_raw,
                "meta": meta,
            }
        )
        if index % 20 == 0 or index == total:
            print(f"[WT v2] 推理进度 {index}/{total}，已用 {time.time() - started:.1f}s")
    write_jsonl(predictions_path, rows)
    print(f"[WT v2] 预测已写入: {predictions_path}（{len(rows)} 条）")
    return rows


def evaluate_predictions(rows: List[dict], predictions_path: Path) -> Tuple[dict, int]:
    gates = load_gate_module()
    try:
        report = gates.compute_gates(rows)
    except gates.GateDataError as exc:
        print(f"[FATAL] 门禁输入数据不可用: {exc}", file=sys.stderr)
        return {"passed": False, "gates": [], "total": len(rows)}, 2
    gates.print_report(report)
    report_path = predictions_path.with_suffix(".gates.json")
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(
        json.dumps({"predictions": str(predictions_path), "result": report}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(f"[WT v2] 门禁报告已写入: {report_path}")
    exit_code = gates.exit_code_for(report)
    if exit_code != 0:
        print("[FAIL] 门禁未通过：该 adapter 不许接真机，请先修数据/训练配置。", file=sys.stderr)
    return report, exit_code


def _resolve_adapter_dir(args: argparse.Namespace) -> Path:
    raw = Path(args.adapter or args.out).expanduser()
    candidates = [raw] if raw.is_absolute() else [Path.cwd() / raw, PLUGIN_ROOT / raw]
    for candidate in candidates:
        try:
            resolved = candidate.resolve()
        except OSError:
            resolved = candidate
        if (resolved / "adapter_config.json").is_file():
            return resolved
        checkpoints = sorted(
            (item for item in resolved.glob("checkpoint-*") if (item / "adapter_config.json").is_file()),
            key=lambda item: int(item.name.split("-")[-1]) if item.name.split("-")[-1].isdigit() else -1,
            reverse=True,
        )
        if checkpoints:
            return checkpoints[0].resolve()
    print(
        f"[FATAL] 找不到 LoRA adapter（adapter_config.json）: {args.adapter or args.out}\n"
        "修复: 先训练出 adapter，或用 --adapter 指向包含 adapter_config.json 的目录"
        "（也可以是 checkpoint-XXX 子目录）。",
        file=sys.stderr,
    )
    raise SystemExit(2)


def run_eval_only(args: argparse.Namespace, modules: Dict[str, Any]) -> int:
    data_path = _resolve_existing(
        args.data,
        "评测集 --data",
        "python scripts/tools/build_wt_v2_dataset.py --out-dir datasets/wt_v2_sft",
    )
    adapter_dir = _resolve_adapter_dir(args)
    records = load_records(data_path, limit=args.max_samples)
    print(f"[WT v2] eval-only: data={data_path}（{len(records)} 条）| adapter={adapter_dir}")

    model, tokenizer, device = load_model_and_tokenizer(
        args, modules, adapter_dir=adapter_dir, for_training=False
    )
    predictions_path = _resolve_output(args.predictions or (Path(args.out) / "predictions.jsonl"))
    rows = run_predictions(args, modules, model, tokenizer, records, predictions_path, device)
    _report, exit_code = evaluate_predictions(rows, predictions_path)
    return exit_code


# --------------------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------------------
def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="WorldTranslator v2 真 QLoRA 训练 / 推理 / 门禁（云端 GPU；不做本地训练降级）",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--base-model", type=str, default=DEFAULT_BASE_MODEL, help="基座模型 HF 名称或本地路径")
    parser.add_argument("--data", type=str, default=DEFAULT_DATA, help="训练集（或 --eval-only 时的评测集）")
    parser.add_argument("--val-data", type=str, default=DEFAULT_VAL_DATA, help="验证集（训练时用于 eval_loss）")
    parser.add_argument("--out", type=str, default=DEFAULT_OUT, help="adapter / checkpoint 输出目录")
    parser.add_argument("--adapter", type=str, default=None, help="--eval-only 时加载的 adapter 目录（默认用 --out）")
    parser.add_argument("--epochs", type=float, default=1.0, help="训练轮数，允许小数（如 0.5 用于二次训练）")
    parser.add_argument("--lr", type=float, default=1e-4)
    parser.add_argument("--batch-size", type=int, default=4)
    parser.add_argument("--grad-accum", type=int, default=4)
    parser.add_argument("--max-length", type=int, default=2560)
    parser.add_argument("--save-steps", type=int, default=100)
    parser.add_argument("--eval-steps", type=int, default=100)
    parser.add_argument("--seed", type=int, default=2026)
    parser.add_argument("--lora-r", type=int, default=16)
    parser.add_argument("--lora-alpha", type=int, default=32)
    parser.add_argument("--lora-dropout", type=float, default=0.05)
    parser.add_argument(
        "--field-weighting",
        action="store_true",
        help="关键字段加权 loss：四态/目的地/原语等关键 token ×3，脚手架 ×0.3（默认关）",
    )
    parser.add_argument(
        "--init-adapter",
        type=str,
        default=None,
        help="二次训练：以已有 adapter 目录为初值继续训练（不需要 trainer_state）",
    )
    kernels = parser.add_mutually_exclusive_group()
    kernels.add_argument(
        "--no-kernels",
        dest="no_kernels",
        action="store_true",
        default=True,
        help="强制 use_kernels=False（默认开启，本脚本不允许打开 kernels）",
    )
    kernels.add_argument(
        "--allow-kernels",
        dest="no_kernels",
        action="store_false",
        help="仅为兼容旧命令保留：会被忽略，kernels 仍然强制关闭",
    )
    parser.add_argument("--resume", action="store_true", help="从 --out 下最新的 checkpoint-* 续训")
    parser.add_argument("--eval-only", action="store_true", help="只加载 adapter 推理 + 门禁，不训练")
    parser.add_argument(
        "--predictions",
        type=str,
        default=None,
        help="预测 JSONL 输出路径（--eval-only 默认 <out>/predictions.jsonl；训练后默认 <out>/predictions_val.jsonl）",
    )
    parser.add_argument("--max-new-tokens", type=int, default=1024, help="生成上限")
    parser.add_argument("--max-samples", type=int, default=0, help="只用前 N 条训练/评测样本（0=全部，本地小样本自测用）")
    parser.add_argument("--max-val-samples", type=int, default=0, help="验证集最多读取 N 条（0=全部）")
    parser.add_argument("--gate-samples", type=int, default=200, help="训练后门禁抽测条数（0=全部）")
    parser.add_argument("--skip-final-gates", action="store_true", help="训练后不跑门禁（不推荐）")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    force_utf8_stdio()
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    if not args.no_kernels:
        print("[WARN] --allow-kernels 被忽略：kernels 必须关闭（USE_KERNELS=0 + use_kernels=False）。", file=sys.stderr)
    if args.max_length < 512:
        parser.error("--max-length 太短（< 512），assistant-only 标签会被截没")
    if args.epochs <= 0:
        parser.error("--epochs 必须 > 0（允许小数，如 0.5 用于二次训练）")
    if args.batch_size < 1 or args.grad_accum < 1:
        parser.error("--batch-size / --grad-accum 必须 >= 1")

    print(
        f"[WT v2] 配置: base={args.base_model} r={args.lora_r} alpha={args.lora_alpha} "
        f"dropout={args.lora_dropout} epochs={args.epochs} lr={args.lr} "
        f"batch={args.batch_size}x{args.grad_accum} max_len={args.max_length} "
        f"save={args.save_steps} eval={args.eval_steps} seed={args.seed} kernels=off"
    )

    modules = require_ml_stack()
    try:
        if args.eval_only:
            return run_eval_only(args, modules)
        return run_train(args, modules)
    except DatasetFormatError as exc:
        print(f"[FATAL] 数据集格式错误: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
