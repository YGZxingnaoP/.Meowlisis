# -*- coding: utf-8 -*-
"""本机实测 WT v2：加载 Qwen3-1.7B + LoRA adapter，跑校验集前 N 条，逐条校验 JSON/语义。

基座默认取插件内 `checkpoints/Qwen3-1.7B`（本地已放好），也可以显式传：

    runtime\\311\\python.exe plugins\\stardew_embodiment\\scripts\\test_wt_local.py \
        --adapter plugins\\stardew_embodiment\\checkpoints\\wt_v2_lora_r3 \
        --data plugins\\stardew_embodiment\\datasets\\wt_v2_sft\\val.jsonl --limit 12
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
from pathlib import Path

PLUGIN = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN))

import torch  # noqa: E402
from peft import PeftModel  # noqa: E402
from transformers import AutoModelForCausalLM, AutoTokenizer  # noqa: E402

from agent.world_translator_v2 import WT_V2_JSON_SCHEMA  # noqa: E402


def _validate(parsed: dict) -> None:
    """本机快速校验：顶层字段齐全 + 关键枚举合法（完整门禁在云端跑）。"""
    required = WT_V2_JSON_SCHEMA.get("required") or []
    missing = [k for k in required if k not in parsed]
    if missing:
        raise ValueError(f"缺少字段 {missing}")
    allowed = set(WT_V2_JSON_SCHEMA["properties"]["destination_resolution_mode"]["enum"])
    mode = parsed.get("destination_resolution_mode")
    if mode not in allowed:
        raise ValueError(f"destination_resolution_mode 非法: {mode!r}")
    dest = parsed.get("destination") or {}
    if not str(dest.get("map_name") or "").strip():
        raise ValueError("destination.map_name 为空")
    if not str(parsed.get("map") or "").strip():
        raise ValueError("map 为空")


def load_jsonl(path: Path, limit: int):
    rows = []
    with path.open(encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            rows.append(json.loads(line))
            if len(rows) >= limit:
                break
    return rows


def render(tokenizer, messages, add_generation_prompt: bool) -> str:
    kwargs = {"tokenize": False, "add_generation_prompt": add_generation_prompt}
    template = getattr(tokenizer, "chat_template", "") or ""
    if "enable_thinking" in template:
        kwargs["enable_thinking"] = False
    return tokenizer.apply_chat_template(list(messages), **kwargs)


def extract_json(text: str) -> str:
    """从模型输出里截取第一个平衡的 JSON 对象。"""
    start = text.find("{")
    if start < 0:
        return ""
    depth = 0
    in_str = False
    esc = False
    for i in range(start, len(text)):
        ch = text[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[start:i + 1]
    return ""


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default=None,
                    help="Qwen3-1.7B 基座目录；省略则用插件内 checkpoints/Qwen3-1.7B")
    ap.add_argument("--adapter", required=True)
    ap.add_argument("--data", required=True)
    ap.add_argument("--limit", type=int, default=12)
    ap.add_argument("--max-new-tokens", type=int, default=768)
    ap.add_argument("--out", default="outputs/local_wt_predictions.jsonl")
    args = ap.parse_args()
    if not args.base:
        local_base = PLUGIN / "checkpoints" / "Qwen3-1.7B"
        if not (local_base / "config.json").exists():
            print(f"[load] 找不到基座：{local_base}（可用 --base 显式指定）")
            return 2
        args.base = str(local_base)

    dev = "cuda" if torch.cuda.is_available() else "cpu"
    dtype = torch.bfloat16 if dev == "cuda" else torch.float32
    print(f"[load] device={dev} dtype={dtype} base={args.base}")
    t0 = time.time()
    tokenizer = AutoTokenizer.from_pretrained(args.base, trust_remote_code=True)
    model = AutoModelForCausalLM.from_pretrained(args.base, torch_dtype=dtype, device_map=None)
    adapter_dir = Path(args.adapter)
    if (adapter_dir / "adapter_model.safetensors").exists():
        model = PeftModel.from_pretrained(model, str(adapter_dir))
        print(f"[load] adapter loaded from {adapter_dir}")
    else:
        print(f"[load][WARN] {adapter_dir} 没有 adapter_model.safetensors，只测基座")
    model.to(dev).eval()
    print(f"[load] done in {time.time()-t0:.1f}s | vram={torch.cuda.memory_allocated()/1e9:.2f}GB" if dev == "cuda"
          else f"[load] done in {time.time()-t0:.1f}s")

    rows = load_jsonl(Path(args.data), args.limit)
    print(f"[data] {len(rows)} 条校验样本，来自 {args.data}")
    ok_json = ok_valid = 0
    lat = []
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8") as fh:
        for i, row in enumerate(rows, 1):
            messages = [m for m in row["messages"] if m["role"] != "assistant"]
            gold = next((m["content"] for m in row["messages"] if m["role"] == "assistant"), "")
            prompt = render(tokenizer, messages, add_generation_prompt=True)
            inputs = tokenizer(prompt, return_tensors="pt", add_special_tokens=False).to(dev)
            t0 = time.time()
            with torch.no_grad():
                generated = model.generate(**inputs, max_new_tokens=args.max_new_tokens,
                                           do_sample=False, temperature=None, top_p=None, top_k=None,
                                           pad_token_id=tokenizer.pad_token_id or tokenizer.eos_token_id)
            text = tokenizer.decode(generated[0][inputs["input_ids"].shape[1]:], skip_special_tokens=True)
            el = time.time() - t0
            lat.append(el)
            raw = extract_json(text)
            parsed = None
            if raw:
                try:
                    parsed = json.loads(raw)
                    ok_json += 1
                except json.JSONDecodeError:
                    parsed = None
            valid = False
            err = ""
            if parsed is not None:
                try:
                    _validate(parsed)
                    valid = True
                    ok_valid += 1
                except Exception as exc:  # noqa: BLE001
                    err = str(exc)[:100]
            gold_parsed = None
            try:
                gold_parsed = json.loads(gold)
            except Exception:  # noqa: BLE001
                pass
            same_state = None
            if parsed and gold_parsed:
                same_state = parsed.get("state") == gold_parsed.get("state")
            print(f"[{i:>2}/{len(rows)}] {el:5.2f}s json={bool(parsed)} schema_ok={valid} "
                  f"pred_mode={parsed.get('destination_resolution_mode') if parsed else None} "
                  f"gold_mode={gold_parsed.get('destination_resolution_mode') if gold_parsed else None}"
                  + (f" err={err}" if err else ""))
            fh.write(json.dumps({"index": i, "text": text, "parsed": parsed,
                                 "valid": valid, "gold": gold, "elapsed": round(el, 2)},
                                ensure_ascii=False) + "\n")

    n = len(rows)
    print("\n==== 本机实测汇总 ====")
    print(f"样本 {n} | JSON 可解析 {ok_json}/{n} = {ok_json/max(1,n):.1%} | schema 通过 {ok_valid}/{n} = {ok_valid/max(1,n):.1%}")
    if lat:
        print(f"单条耗时 平均 {sum(lat)/len(lat):.2f}s 最大 {max(lat):.2f}s")
    print(f"[report] {out_path}")
    return 0 if ok_valid == n else 1


if __name__ == "__main__":
    raise SystemExit(main())
