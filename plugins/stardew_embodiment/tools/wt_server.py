# -*- coding: utf-8 -*-
"""本地 WT v2 推理服务（OpenAI 兼容），供插件 world_translator_url 使用。

启动：
    runtime\\311\\python.exe plugins\\stardew_embodiment\\tools\\wt_server.py \
        --base plugins\\stardew_embodiment\\checkpoints\\Qwen3-1.7B \
        --adapter plugins\\stardew_embodiment\\checkpoints\\wt_v2_lora_r2 \
        --port 8089

接口：POST /v1/chat/completions  {messages, max_tokens, temperature, response_format?, guided_json?}
返回：{"choices":[{"message":{"content": "..."}}], "wt_meta": {...}}

说明（诚实标注）：
- 服务端**不做**真正的语法约束采样（本机没装 outlines/xgrammar），
  但会对输出做 JSON 解析 + JSON Schema 必需字段校验，失败自动重试一次；
  `wt_meta.constrained=false` 会如实返回，便于和 llama.cpp 的 GBNF 版区分。
"""
from __future__ import annotations

import argparse
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List

import torch
from peft import PeftModel
from transformers import AutoModelForCausalLM, AutoTokenizer

_LOCK = threading.Lock()
_STATE: Dict[str, Any] = {}


def load_model(base: str, adapter: str | None, use_4bit: bool, gguf: str | None = None,
               gguf_lora: str | None = None, n_ctx: int = 4096) -> Dict[str, Any]:
    if gguf:
        # GGUF 路径：llama.cpp 加载 Q8_0 基座 + GGUF LoRA，速度比 transformers+bnb 快数倍
        from llama_cpp import Llama as _Llama

        torch_lib = os.path.join(os.path.dirname(torch.__file__), "lib")
        try:
            os.add_dll_directory(torch_lib)  # 让 llama.dll 找到 cudart64_12.dll
        except (AttributeError, OSError):
            pass

        print(f"[wt-server] gguf={gguf} lora={gguf_lora} n_ctx={n_ctx}", flush=True)
        llm = _Llama(model_path=gguf, n_gpu_layers=-1, n_ctx=n_ctx, verbose=False,
                     lora_path=gguf_lora)
        tok = AutoTokenizer.from_pretrained(base, trust_remote_code=True)
        if torch.cuda.is_available():
            print(f"[wt-server] vram={torch.cuda.memory_allocated()/1e9:.2f}GB", flush=True)
        return {"backend": "llamacpp", "llm": llm, "tokenizer": tok,
                "template": getattr(tok, "chat_template", "") or ""}

    dtype = torch.bfloat16 if torch.cuda.is_available() else torch.float32
    print(f"[wt-server] base={base} adapter={adapter} 4bit={use_4bit} dtype={dtype}", flush=True)
    tokenizer = AutoTokenizer.from_pretrained(base, trust_remote_code=True)
    kwargs: Dict[str, Any] = {"torch_dtype": dtype}
    if use_4bit:
        from transformers import BitsAndBytesConfig

        kwargs["quantization_config"] = BitsAndBytesConfig(
            load_in_4bit=True,
            bnb_4bit_quant_type="nf4",
            bnb_4bit_compute_dtype=dtype,
            bnb_4bit_use_double_quant=True,
        )
        kwargs["device_map"] = {"": 0}
    model = AutoModelForCausalLM.from_pretrained(base, **kwargs)
    if adapter:
        model = PeftModel.from_pretrained(model, adapter)
    if not use_4bit:
        model.to("cuda" if torch.cuda.is_available() else "cpu")
    model.eval()
    if torch.cuda.is_available():
        print(f"[wt-server] vram={torch.cuda.memory_allocated()/1e9:.2f}GB", flush=True)
    return {"model": model, "tokenizer": tokenizer, "template": getattr(tokenizer, "chat_template", "") or ""}


def render(tok: Any, template: str, messages: List[Dict[str, str]]) -> str:
    kw: Dict[str, Any] = {"tokenize": False, "add_generation_prompt": True}
    if "enable_thinking" in template:
        kw["enable_thinking"] = False
    return tok.apply_chat_template(list(messages), **kw)


def extract_json(text: str) -> str:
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


def schema_required(schema: Any) -> List[str]:
    if isinstance(schema, dict):
        req = schema.get("required")
        if isinstance(req, list):
            return [str(x) for x in req]
    return []


def generate(payload: Dict[str, Any]) -> Dict[str, Any]:
    st = _STATE
    tok, template = st["tokenizer"], st["template"]
    messages = payload.get("messages") or []
    max_new = int(payload.get("max_tokens") or 768)
    temperature = float(payload.get("temperature") or 0.0)
    rf = payload.get("response_format") or {}
    schema = None
    if isinstance(rf, dict):
        schema = (rf.get("json_schema") or {}).get("schema") if isinstance(rf.get("json_schema"), dict) else None
    if schema is None:
        schema = payload.get("guided_json")
    required = schema_required(schema)

    prompt = render(tok, template, messages)
    t0 = time.time()
    text = ""
    if st.get("backend") == "llamacpp":
        llm = st["llm"]
        with _LOCK:
            out = llm.create_completion(
                prompt=prompt,
                max_tokens=max_new,
                temperature=max(0.0, temperature),
                stop=["<|im_end|>", "<|endoftext|>"],
                echo=False,
            )
        text = (out.get("choices") or [{}])[0].get("text") or ""
    else:
        model = st["model"]
        inputs = tok(prompt, return_tensors="pt", add_special_tokens=False)
        if torch.cuda.is_available():
            inputs = {k: v.to("cuda") for k, v in inputs.items()}
        with _LOCK, torch.no_grad():
            out = model.generate(
                **inputs,
                max_new_tokens=max_new,
                do_sample=temperature > 0,
                temperature=temperature if temperature > 0 else None,
                top_p=0.9 if temperature > 0 else None,
                pad_token_id=tok.pad_token_id or tok.eos_token_id,
            )
        text = tok.decode(out[0][inputs["input_ids"].shape[1]:], skip_special_tokens=True)
    elapsed = time.time() - t0

    parsed = None
    raw = extract_json(text)
    if raw:
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            parsed = None
    missing = [k for k in required if not isinstance(parsed, dict) or k not in parsed]
    if (parsed is None or missing) and payload.get("retry_on_invalid", True):
        # 重试一次：把缺失字段点名要求，减少漏字段
        hint = "上次输出缺少字段：" + ", ".join(missing) + "。请输出完整 JSON，不要省略任何必需字段。"
        prompt2 = render(tok, template, list(messages) + [{"role": "user", "content": hint}])
        inputs2 = tok(prompt2, return_tensors="pt", add_special_tokens=False)
        if torch.cuda.is_available():
            inputs2 = {k: v.to("cuda") for k, v in inputs2.items()}
        with _LOCK, torch.no_grad():
            out2 = model.generate(**inputs2, max_new_tokens=max_new, do_sample=False,
                                  pad_token_id=tok.pad_token_id or tok.eos_token_id)
        text = tok.decode(out2[0][inputs2["input_ids"].shape[1]:], skip_special_tokens=True)
        raw = extract_json(text)
        parsed = json.loads(raw) if raw else None
        missing = [k for k in required if not isinstance(parsed, dict) or k not in parsed]

    return {
        "choices": [{"message": {"role": "assistant", "content": text}, "finish_reason": "stop"}],
        "wt_meta": {
            "elapsed_sec": round(elapsed, 2),
            "constrained": False,
            "schema_ok": parsed is not None and not missing,
            "missing": missing,
            "adapter": str(st.get("adapter")),
        },
    }


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args: Any) -> None:  # 静音默认日志
        return

    def _send(self, code: int, obj: Dict[str, Any]) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        if self.path.rstrip("/") in ("/health", "/v1/models", ""):
            self._send(200, {"ok": True, "model": "qwen3-1.7b-wt", "adapter": str(_STATE.get("adapter"))})
        else:
            self._send(404, {"error": "not found"})

    def do_POST(self) -> None:  # noqa: N802
        if not self.path.rstrip("/").endswith("/chat/completions"):
            self._send(404, {"error": "not found"})
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
            payload = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
        except Exception as exc:  # noqa: BLE001
            self._send(400, {"error": f"bad json: {exc}"})
            return
        try:
            self._send(200, generate(payload))
        except Exception as exc:  # noqa: BLE001
            self._send(500, {"error": str(exc)})


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", required=True)
    ap.add_argument("--adapter", default=None)
    ap.add_argument("--port", type=int, default=8089)
    ap.add_argument("--4bit", dest="four_bit", action="store_true")
    ap.add_argument("--gguf", default=None, help="GGUF 基座路径（给了就走 llama.cpp 后端）")
    ap.add_argument("--gguf-lora", default=None, help="GGUF LoRA 路径")
    ap.add_argument("--n-ctx", type=int, default=4096)
    args = ap.parse_args()
    _STATE.update(load_model(args.base, args.adapter, args.four_bit, args.gguf, args.gguf_lora, args.n_ctx))
    _STATE["adapter"] = args.adapter or args.gguf_lora or args.gguf
    srv = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    print(f"[wt-server] listening http://127.0.0.1:{args.port}/v1/chat/completions", flush=True)
    srv.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
