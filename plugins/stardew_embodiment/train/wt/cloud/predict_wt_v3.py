#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""用训练好的学生模型对 test.jsonl 生成预测，产出 WT v3 门禁需要的 preds.jsonl。"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import torch
from transformers import AutoModelForCausalLM, AutoTokenizer

PLUGIN_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(PLUGIN_ROOT))

from agent.grounding.wt_schema import valid_maps_for_input  # noqa: E402


def load_rows(path: Path) -> list:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def main() -> int:
    parser = argparse.ArgumentParser(description="WT v3 学生模型预测")
    parser.add_argument("--base", required=True)
    parser.add_argument("--adapter", default="")
    parser.add_argument("--data", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--max-new-tokens", type=int, default=768)
    args = parser.parse_args()

    tok = AutoTokenizer.from_pretrained(args.base, trust_remote_code=True)
    model = AutoModelForCausalLM.from_pretrained(args.base, torch_dtype=torch.bfloat16,
                                                 device_map={"": 0}, trust_remote_code=True)
    if args.adapter:
        from peft import PeftModel

        model = PeftModel.from_pretrained(model, args.adapter)
    model.eval()

    rows = load_rows(args.data)
    if args.limit:
        rows = rows[: args.limit]
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with args.out.open("w", encoding="utf-8") as f:
        for idx, rec in enumerate(rows):
            messages = rec["messages"][:2]
            tpl = getattr(tok, "chat_template", "") or ""
            kw = {"tokenize": False, "add_generation_prompt": True}
            if "enable_thinking" in tpl:
                kw["enable_thinking"] = False
            text = tok.apply_chat_template(messages, **kw)
            enc = tok(text, return_tensors="pt", truncation=True, max_length=2048,
                      add_special_tokens=False).to(model.device)
            with torch.no_grad():
                out = model.generate(**enc, max_new_tokens=args.max_new_tokens, do_sample=False,
                                     pad_token_id=tok.pad_token_id or tok.eos_token_id)
            raw = tok.decode(out[0][enc["input_ids"].shape[1]:], skip_special_tokens=True)
            pred = None
            hallucinated = False
            try:
                pred = json.loads(raw)
            except Exception:  # noqa: BLE001
                pred = None
            if isinstance(pred, dict):
                allowed = valid_maps_for_input(rec["wt_input"])
                dest = (pred.get("destination") or {}).get("map_name")
                if dest and allowed and str(dest) not in allowed:
                    hallucinated = True
                snap_ids = {str(o.get("id")) for o in (rec["wt_input"].get("local_snapshot") or {}).get("objects") or []}
                for obj in pred.get("relevant_objects") or []:
                    if snap_ids and str(obj.get("id")) not in snap_ids:
                        hallucinated = True
            f.write(json.dumps({"id": rec.get("id"), "gold": rec["gold"], "wt_input": rec["wt_input"],
                                "pred": pred, "raw_text": raw, "hallucinated": hallucinated},
                               ensure_ascii=False) + "\n")
            if (idx + 1) % 100 == 0:
                print(f"[predict] {idx + 1}/{len(rows)}", flush=True)
    print(f"[predict] 写出 {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
