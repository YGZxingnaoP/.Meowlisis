# -*- coding: utf-8 -*-
"""用 llama.cpp 服务端跑 WT 验证集（和省心的 transformers 路径同一套打分）。

    python scripts/test_wt_llamacpp_eval.py --limit 20 --out outputs/wt_r3_gguf.jsonl
"""
from __future__ import annotations

import argparse
import json
import time
import urllib.request
from pathlib import Path

PLUGIN = Path(__file__).resolve().parents[1]
import sys

sys.path.insert(0, str(PLUGIN))
from agent.world_translator_v2 import WT_V2_JSON_SCHEMA, WT_V2_SYSTEM_PROMPT  # noqa: E402


def post(url: str, payload: dict, timeout: float = 180.0) -> dict:
    req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"),
                                 headers={"Content-Type": "application/json"}, method="POST")
    return json.loads(urllib.request.urlopen(req, timeout=timeout).read().decode("utf-8"))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://127.0.0.1:8089/v1/chat/completions")
    ap.add_argument("--data", default=str(PLUGIN / "datasets" / "wt_v2_sft" / "val.jsonl"))
    ap.add_argument("--limit", type=int, default=20)
    ap.add_argument("--out", default=str(PLUGIN / "outputs" / "wt_r3_gguf.jsonl"))
    ap.add_argument("--max-tokens", type=int, default=384)
    ap.add_argument("--no-constrained", action="store_true", help="不发送 json_schema 约束")
    args = ap.parse_args()

    rows = [json.loads(line) for line in Path(args.data).read_text(encoding="utf-8").splitlines() if line.strip()]
    rows = rows[: args.limit]
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    results = []
    for idx, row in enumerate(rows, 1):
        messages = row["messages"]
        system = next((m["content"] for m in messages if m["role"] == "system"), WT_V2_SYSTEM_PROMPT)
        user = next(m["content"] for m in messages if m["role"] == "user")
        gold = next(m["content"] for m in messages if m["role"] == "assistant")
        payload = {
            "model": "qwen3-1.7b-wt",
            "temperature": 0.0,
            "max_tokens": args.max_tokens,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "chat_template_kwargs": {"enable_thinking": False},
        }
        if not args.no_constrained:
            payload["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": "WTOutputV2", "strict": True, "schema": WT_V2_JSON_SCHEMA},
            }
        t0 = time.time()
        try:
            resp = post(args.url, payload)
            text = resp["choices"][0]["message"]["content"]
        except Exception as exc:  # noqa: BLE001
            text = f"<request failed: {exc}>"
        elapsed = round(time.time() - t0, 2)
        parsed = None
        start, end = text.find("{"), text.rfind("}")
        if start >= 0 and end > start:
            try:
                parsed = json.loads(text[start:end + 1])
            except json.JSONDecodeError:
                parsed = None
        results.append({"index": idx, "elapsed": elapsed, "text": text, "parsed": parsed, "gold": gold})
        print(f"[{idx}/{len(rows)}] {elapsed:5.1f}s json={parsed is not None} "
              f"mode={((parsed or {}).get('destination_resolution_mode'))}", flush=True)

    out_path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in results), encoding="utf-8")
    avg = sum(r["elapsed"] for r in results) / max(1, len(results))
    print(f"[done] {len(results)} 条，平均 {avg:.2f}s → {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
