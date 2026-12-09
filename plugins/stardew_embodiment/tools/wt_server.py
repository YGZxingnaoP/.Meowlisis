"""本地 WT v3 推理服务（OpenAI 兼容），供插件 world_translator_url 使用。"""
from __future__ import annotations

import argparse
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Tuple

import torch
from peft import PeftModel
from transformers import AutoModelForCausalLM, AutoTokenizer

_LOCK = threading.Lock()
_STATE: Dict[str, Any] = {}
_GRAMMAR_CACHE: Dict[str, Any] = {}

def load_model(base: str, adapter: str | None, use_4bit: bool, gguf: str | None = None,
               gguf_lora: str | None = None, n_ctx: int = 4096) -> Dict[str, Any]:
    if gguf:
        torch_lib = os.path.join(os.path.dirname(torch.__file__), "lib")
        try:
            os.add_dll_directory(torch_lib)
        except (AttributeError, OSError):
            pass
        from llama_cpp import Llama as _Llama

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

def _generate(st: Dict[str, Any], prompt: str, max_new: int, temperature: float,
              schema: Any = None) -> Tuple[str, bool, str]:
    tok = st["tokenizer"]
    if st.get("backend") == "llamacpp":
        llm = st["llm"]
        grammar = None
        if isinstance(schema, dict):
            key = json.dumps(schema, ensure_ascii=False, sort_keys=True)
            if key in _GRAMMAR_CACHE:
                grammar = _GRAMMAR_CACHE[key]
            else:
                try:
                    from llama_cpp import LlamaGrammar

                    grammar = LlamaGrammar.from_json_schema(key)
                    _GRAMMAR_CACHE[key] = grammar
                except Exception as exc:
                    print(f"[wt-server] GBNF 不可用，降级为自由生成：{type(exc).__name__}: {exc}", flush=True)
        with _LOCK:
            out = llm.create_completion(
                prompt=prompt, max_tokens=max_new, temperature=max(0.0, temperature),
                stop=["<|im_end|>", "<|endoftext|>"], echo=False, grammar=grammar,
            )
        choice = (out.get("choices") or [{}])[0]
        return ((choice.get("text") or ""), grammar is not None,
                str(choice.get("finish_reason") or "stop"))
    model = st["model"]
    inputs = tok(prompt, return_tensors="pt", add_special_tokens=False)
    if torch.cuda.is_available():
        inputs = {k: v.to("cuda") for k, v in inputs.items()}
    with _LOCK, torch.no_grad():
        out = model.generate(
            **inputs, max_new_tokens=max_new,
            do_sample=temperature > 0,
            temperature=temperature if temperature > 0 else None,
            top_p=0.9 if temperature > 0 else None,
            pad_token_id=tok.pad_token_id or tok.eos_token_id,
        )
    gen_ids = out[0][inputs["input_ids"].shape[1]:]
    # HF 后端没有 finish_reason，用「是否打满 max_new」判断截断，让上层能拒绝被截断的输出
    finish = "length" if int(gen_ids.shape[0]) >= max_new else "stop"
    return tok.decode(gen_ids, skip_special_tokens=True), False, finish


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
    text, constrained, finish_reason = _generate(st, prompt, max_new, temperature, schema=schema)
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
        hint = "上次输出缺少字段：" + ", ".join(missing) + "。请输出完整 JSON，不要省略任何必需字段。"
        retry_msgs = list(messages) + [
            {"role": "assistant", "content": (raw or text)[:1200]},
            {"role": "user", "content": hint},
        ]
        prompt2 = render(tok, template, retry_msgs)
        text, _, finish_reason = _generate(st, prompt2, max_new, 0.0, schema=schema)
        raw = extract_json(text)
        try:
            parsed = json.loads(raw) if raw else None
        except json.JSONDecodeError as exc:
            parsed = None
            self_parse_error = f"JSONDecodeError: {exc}"
        missing = [k for k in required if not isinstance(parsed, dict) or k not in parsed]

    content = raw if raw else text
    return {
        "choices": [{"message": {"role": "assistant", "content": content}, "finish_reason": finish_reason}],
        "wt_meta": {
            "elapsed_sec": round(elapsed, 2),
            "constrained": bool(constrained),
            "schema_ok": parsed is not None and not missing,
            "missing": missing,
            "parse_error": locals().get("self_parse_error", ""),
            "adapter": str(st.get("adapter")),
        },
    }

class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args: Any) -> None:
        return

    def _send(self, code: int, obj: Dict[str, Any]) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        if self.path.rstrip("/") in ("/health", "/v1/models", ""):
            self._send(200, {"ok": True, "model": "qwen3-1.7b-wt", "adapter": str(_STATE.get("adapter"))})
        else:
            self._send(404, {"error": "not found"})

    def do_POST(self) -> None:
        if not self.path.rstrip("/").endswith("/chat/completions"):
            self._send(404, {"error": "not found"})
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
            payload = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
        except Exception as exc:
            self._send(400, {"error": f"bad json: {exc}"})
            return
        try:
            self._send(200, generate(payload))
        except Exception as exc:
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
