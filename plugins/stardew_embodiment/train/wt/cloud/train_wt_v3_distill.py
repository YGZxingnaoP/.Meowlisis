"""WT v3 两阶段蒸馏训练（RTX 4090 24GB：Stage A 强师软标签 / Stage B 学生 LoRA）。"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import torch
import torch.nn.functional as F
from torch.utils.data import DataLoader, Dataset, WeightedRandomSampler
from transformers import AutoModelForCausalLM, AutoTokenizer

CRITICAL_KEYS = ('"destination_resolution_mode"', '"map_name"', '"primitive_cmd"', '"execution_owner"')
CRITICAL_WEIGHT = 2.5
TOP_K = 16
KL_TEMPERATURE = 2.0
KL_ALPHA = 0.30
FAMILY_SAMPLE_WEIGHT = {
    "explore": 0.75, "chop_tree": 1.35, "clear_area": 1.30, "refill_can": 1.25,
    "ship_items": 1.25, "store_items": 1.20, "mine_rock": 1.20, "crop_work": 1.15,
    "fish": 1.15, "pet_animal": 1.05, "npc_interact": 1.05, "home_and_escalate": 1.00,
}

def read_jsonl(path: Path) -> List[Dict[str, Any]]:
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            rows.append(json.loads(line))
    return rows

def tokenizer_fingerprint(tok) -> str:
    vocab = getattr(tok, "get_vocab", None)
    if vocab is None:
        raise RuntimeError("tokenizer 不支持 get_vocab，无法做词表一致性校验")
    payload = json.dumps(sorted(vocab().items()), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()

def encode_record(tok, messages: List[Dict[str, str]], max_length: int) -> Dict[str, Any]:
    """assistant-only 监督：prefix 部分 label=-100；同时返回 crítico 字段的 token 权重。"""
    full_text = tok.apply_chat_template(messages, tokenize=False)
    prefix_text = tok.apply_chat_template(messages[:-1], tokenize=False, add_generation_prompt=True)
    enc = tok(full_text, return_offsets_mapping=True, truncation=False)
    ids = list(enc["input_ids"])
    offsets = list(enc["offset_mapping"])
    prefix_ids = tok(prefix_text, truncation=False)["input_ids"]
    prefix_len = len(prefix_ids)
    if ids[:prefix_len] != prefix_ids:
        raise RuntimeError("chat template 前缀与完整文本不一致：tokenizer 模板不可逆，无法做 assistant-only loss")
    if len(ids) > max_length:
        ids = ids[:max_length]
        offsets = offsets[:max_length]
    labels = [-100] * min(prefix_len, len(ids)) + ids[min(prefix_len, len(ids)):]
    assistant_text = full_text[len(prefix_text):]
    key_spans: List[Tuple[int, int]] = []
    for key in CRITICAL_KEYS:
        for m in re.finditer(re.escape(key), assistant_text):
            key_spans.append((m.start(), min(len(assistant_text), m.start() + len(key) + 40)))
    base = len(prefix_text)
    weights = []
    for idx, (start, end) in enumerate(offsets):
        if idx < prefix_len:
            weights.append(0.0)
            continue
        rel_start, rel_end = start - base, end - base
        critical = any(rel_end > a and rel_start < b for a, b in key_spans)
        weights.append(CRITICAL_WEIGHT if critical else 1.0)
    weights = weights[: len(ids)]
    return {"ids": ids, "labels": labels, "weights": weights, "prefix_len": prefix_len}

class WTDistillDataset(Dataset):
    def __init__(self, rows: List[Dict[str, Any]], tok, max_length: int,
                 teacher: Optional[Dict[int, Dict[str, torch.Tensor]]] = None) -> None:
        self.rows = rows
        self.tok = tok
        self.max_length = max_length
        self.teacher = teacher or {}
        self.cache: Dict[int, Dict[str, Any]] = {}

    def __len__(self) -> int:
        return len(self.rows)

    def __getitem__(self, index: int) -> Dict[str, Any]:
        if index not in self.cache:
            rec = self.rows[index]
            item = encode_record(self.tok, rec["messages"], self.max_length)
            item["teacher"] = self.teacher.get(index)
            self.cache[index] = item
        return self.cache[index]

def collate(batch: List[Dict[str, Any]]) -> Dict[str, Any]:
    max_len = max(len(b["ids"]) for b in batch)
    input_ids = torch.zeros((len(batch), max_len), dtype=torch.long)
    labels = torch.full((len(batch), max_len), -100, dtype=torch.long)
    weights = torch.zeros((len(batch), max_len), dtype=torch.float)
    attn = torch.zeros((len(batch), max_len), dtype=torch.long)
    for i, b in enumerate(batch):
        n = len(b["ids"])
        input_ids[i, :n] = torch.tensor(b["ids"], dtype=torch.long)
        labels[i, :n] = torch.tensor(b["labels"], dtype=torch.long)
        weights[i, :n] = torch.tensor(b["weights"], dtype=torch.float)
        attn[i, :n] = 1
    teacher_ids = None
    teacher_probs = None
    teacher_mask = None
    if all(b.get("teacher") is not None for b in batch):
        t_max = max(int(b["teacher"]["ids"].shape[0]) for b in batch)
        teacher_ids = torch.zeros((len(batch), t_max, TOP_K), dtype=torch.long)
        teacher_probs = torch.zeros((len(batch), t_max, TOP_K), dtype=torch.float)
        teacher_mask = torch.zeros((len(batch), t_max), dtype=torch.float)
        for i, b in enumerate(batch):
            t = b["teacher"]
            n = int(t["ids"].shape[0])
            teacher_ids[i, :n] = t["ids"].long()
            teacher_probs[i, :n] = t["probs"].float()
            teacher_mask[i, :n] = 1.0
    return {"input_ids": input_ids, "attention_mask": attn, "labels": labels, "weights": weights,
            "teacher_ids": teacher_ids, "teacher_probs": teacher_probs, "teacher_mask": teacher_mask}

def weighted_ce(logits: torch.Tensor, labels: torch.Tensor, weights: torch.Tensor) -> torch.Tensor:
    """只统计 assistant token 的加权 CE（关键决策字段 2.5x）。"""
    shift_logits = logits[:, :-1, :].contiguous()
    shift_labels = labels[:, 1:].contiguous()
    shift_weights = weights[:, 1:].contiguous()
    mask = shift_labels.ne(-100)
    if not bool(mask.any()):
        raise RuntimeError("batch 内没有任何 assistant 监督 token")
    flat_logits = shift_logits[mask].float()
    flat_labels = shift_labels[mask]
    flat_weights = shift_weights[mask].float()
    ce = F.cross_entropy(flat_logits, flat_labels, reduction="none")
    return (ce * flat_weights).sum() / flat_weights.sum().clamp_min(1e-6)

def top16_kl(student_logits: torch.Tensor, teacher_ids: torch.Tensor,
             teacher_probs: torch.Tensor, mask: torch.Tensor,
             temperature: float = KL_TEMPERATURE) -> torch.Tensor:
    """学生仅在其 Top-K 教师支持集上做 KL，避免 151k 全词表 float32 爆显存。"""
    if teacher_ids is None:
        raise RuntimeError("缺少教师软标签，不能计算 KL 项")
    bsz, seq, _ = student_logits.shape
    t_max = teacher_ids.shape[1]
    seq = min(seq, t_max)
    total = torch.zeros((), device=student_logits.device)
    denom = torch.zeros((), device=student_logits.device)
    chunk = 64
    for start in range(0, seq, chunk):
        end = min(seq, start + chunk)
        s = student_logits[:, start:end, :].float() / temperature
        s_top = torch.gather(F.log_softmax(s, dim=-1), dim=-1, index=teacher_ids[:, start:end, :])
        t = F.softmax(teacher_probs[:, start:end, :] / temperature, dim=-1)
        kl = torch.sum(t * (torch.log(t.clamp_min(1e-8)) - s_top), dim=-1)
        m = mask[:, start:end]
        total = total + (kl * m).sum()
        denom = denom + m.sum()
    return total / denom.clamp_min(1.0) * (temperature ** 2)

def build_sampler(rows: List[Dict[str, Any]]) -> WeightedRandomSampler:
    from collections import Counter

    counts = Counter(str(r.get("action_family") or "unknown") for r in rows)
    total = len(rows)
    families = max(1, len(counts))
    weights = []
    for r in rows:
        fam = str(r.get("action_family") or "unknown")
        w = total / (families * max(1, counts[fam]))
        w *= FAMILY_SAMPLE_WEIGHT.get(fam, 1.0)
        weights.append(w)
    return WeightedRandomSampler(weights=weights, num_samples=len(rows), replacement=True)

def stage_verify(args: argparse.Namespace) -> int:
    tok = AutoTokenizer.from_pretrained(args.student, trust_remote_code=True)
    rows = read_jsonl(args.data_dir / "train.jsonl")
    from collections import Counter

    fam = Counter(r.get("action_family") for r in rows)
    print("[verify] 学生词表指纹", tokenizer_fingerprint(tok)[:16], "样本", len(rows))
    print("[verify] 动作族分布", dict(sorted(fam.items())))
    missing = [f for f, n in fam.items() if n == 0]
    if missing:
        raise SystemExit(f"动作族缺失: {missing}")
    if args.logits.exists():
        blob = torch.load(args.logits, map_location="cpu")
        if blob.get("fingerprint") != tokenizer_fingerprint(tok):
            raise SystemExit("教师软标签词表指纹与学生不一致：Stage A 必须用同一 tokenizer")
        if blob.get("assistant_ids_hash") != _assistant_ids_hash(tok, rows):
            raise SystemExit("教师软标签与当前数据/模板不匹配：请重跑 Stage A")
        print("[verify] 教师软标签对齐检查通过")
    for i in range(min(20, len(rows))):
        enc = encode_record(tok, rows[i]["messages"], args.max_length)
        assert len(enc["ids"]) == len(enc["labels"]) == len(enc["weights"])
        assert any(w == CRITICAL_WEIGHT for w in enc["weights"]), f"样本 {i} 没有命中关键字段权重"
    print("[verify] 编码/关键字段权重检查通过（20 条抽样）")
    return 0

def _assistant_ids_hash(tok, rows: List[Dict[str, Any]]) -> str:
    h = hashlib.sha256()
    for r in rows:
        enc = encode_record(tok, r["messages"], 100000)
        h.update(json.dumps(enc["ids"][enc["prefix_len"]:]).encode("utf-8"))
    return h.hexdigest()

def stage_extract(args: argparse.Namespace) -> int:
    rows = read_jsonl(args.data_dir / "train.jsonl")
    tok = AutoTokenizer.from_pretrained(args.teacher, trust_remote_code=True)
    model = AutoModelForCausalLM.from_pretrained(
        args.teacher, device_map="auto", torch_dtype=torch.float16, trust_remote_code=True)
    model.eval()
    fingerprint = tokenizer_fingerprint(tok)
    records: List[Dict[str, torch.Tensor]] = []
    started = time.time()
    with torch.no_grad():
        for idx, rec in enumerate(rows):
            enc = encode_record(tok, rec["messages"], args.max_length)
            input_ids = torch.tensor([enc["ids"]], device=model.device)
            out = model(input_ids=input_ids)
            logits = out.logits[0, : len(enc["ids"]) - 1, :]
            start = max(0, enc["prefix_len"] - 1)
            logits = logits[start:]
            logprobs = F.log_softmax(logits.float(), dim=-1)
            top = torch.topk(logprobs, k=TOP_K, dim=-1)
            records.append({"ids": top.indices.to(torch.int32).cpu(),
                            "probs": top.values.to(torch.float16).cpu()})
            if (idx + 1) % 200 == 0:
                print(f"[extract] {idx + 1}/{len(rows)} 用时 {time.time() - started:.0f}s")
    blob = {"fingerprint": fingerprint,
            "assistant_ids_hash": _assistant_ids_hash(tok, rows),
            "top_k": TOP_K, "records": records}
    args.logits.parent.mkdir(parents=True, exist_ok=True)
    torch.save(blob, args.logits)
    size_mb = args.logits.stat().st_size / 1024 / 1024
    print(f"[extract] 完成 {args.logits} ({size_mb:.1f} MB)，进程退出后强师显存释放")
    return 0

def load_teacher_cache(path: Path, expected_hash: str) -> Dict[int, Dict[str, torch.Tensor]]:
    blob = torch.load(path, map_location="cpu")
    if blob.get("assistant_ids_hash") != expected_hash:
        raise RuntimeError("教师软标签与当前数据不一致（assistant_ids_hash 不同）：请重跑 Stage A")
    return {i: rec for i, rec in enumerate(blob["records"])}

def stage_train(args: argparse.Namespace) -> int:
    from peft import LoraConfig, get_peft_model

    rows = read_jsonl(args.data_dir / "train.jsonl")
    val_rows = read_jsonl(args.data_dir / "val.jsonl") if (args.data_dir / "val.jsonl").exists() else []
    tok = AutoTokenizer.from_pretrained(args.student, trust_remote_code=True)
    if tok.pad_token is None:
        tok.pad_token = tok.eos_token
    fingerprint = tokenizer_fingerprint(tok)
    teacher = None
    if args.logits.exists():
        teacher = load_teacher_cache(args.logits, _assistant_ids_hash(tok, rows))
    elif not args.ce_only:
        raise SystemExit("未找到教师软标签；如确实只做 CE 训练请显式加 --ce-only")

    dataset = WTDistillDataset(rows, tok, args.max_length, teacher)
    sampler = build_sampler(rows)
    loader = DataLoader(dataset, batch_size=args.batch_size, sampler=sampler, collate_fn=collate,
                        num_workers=0)
    val_loader = (DataLoader(WTDistillDataset(val_rows, tok, args.max_length), batch_size=args.batch_size,
                             shuffle=False, collate_fn=collate) if val_rows else None)

    base = AutoModelForCausalLM.from_pretrained(args.student, torch_dtype=torch.bfloat16,
                                                device_map={"": 0}, trust_remote_code=True)
    lora = LoraConfig(r=args.lora_r, lora_alpha=args.lora_r * 2, lora_dropout=0.05,
                      target_modules=["q_proj", "k_proj", "v_proj", "o_proj",
                                      "gate_proj", "up_proj", "down_proj"],
                      task_type="CAUSAL_LM")
    model = get_peft_model(base, lora)
    model.print_trainable_parameters()
    model.train()

    params = [p for p in model.parameters() if p.requires_grad]
    optimizer = torch.optim.AdamW(params, lr=args.lr, weight_decay=0.0)
    steps_per_epoch = math.ceil(len(dataset) / (args.batch_size * args.grad_accum))
    total_steps = steps_per_epoch * args.epochs
    warmup = max(1, int(total_steps * 0.03))
    scheduler = torch.optim.lr_scheduler.LambdaLR(
        optimizer, lambda s: min(1.0, s / warmup) * max(0.0, 1 - s / max(1, total_steps)))

    args.out.mkdir(parents=True, exist_ok=True)
    step = 0
    for epoch in range(args.epochs):
        running = 0.0
        optimizer.zero_grad(set_to_none=True)
        for i, batch in enumerate(loader):
            batch = {k: (v.cuda() if torch.is_tensor(v) else v) for k, v in batch.items()}
            with torch.autocast("cuda", dtype=torch.bfloat16):
                out = model(input_ids=batch["input_ids"], attention_mask=batch["attention_mask"])
            logits = out.logits
            ce = weighted_ce(logits.float(), batch["labels"], batch["weights"])
            if batch.get("teacher_ids") is not None:
                kl = top16_kl(logits[:, :-1, :], batch["teacher_ids"], batch["teacher_probs"],
                              batch["teacher_mask"])
                loss = (1 - KL_ALPHA) * ce + KL_ALPHA * kl
            else:
                kl = torch.zeros((), device=logits.device)
                loss = ce
            (loss / args.grad_accum).backward()
            running += float(loss.detach())
            if (i + 1) % args.grad_accum == 0:
                torch.nn.utils.clip_grad_norm_(params, 1.0)
                optimizer.step()
                scheduler.step()
                optimizer.zero_grad(set_to_none=True)
                step += 1
                if step % args.log_every == 0:
                    print(f"[train] epoch={epoch} step={step}/{total_steps} loss={running / args.log_every:.4f} "
                          f"ce={float(ce):.4f} kl={float(kl):.4f} lr={scheduler.get_last_lr()[0]:.2e}")
                    running = 0.0
                if args.save_every and step % args.save_every == 0:
                    _save_adapter(model, tok, args.out, step)
        if val_loader is not None:
            model.eval()
            losses = []
            with torch.no_grad():
                for batch in val_loader:
                    batch = {k: (v.cuda() if torch.is_tensor(v) else v) for k, v in batch.items()}
                    out = model(input_ids=batch["input_ids"], attention_mask=batch["attention_mask"])
                    losses.append(float(weighted_ce(out.logits.float(), batch["labels"], batch["weights"])))
            print(f"[eval] epoch={epoch} val_ce={sum(losses) / len(losses):.4f}")
            model.train()
    _save_adapter(model, tok, args.out, step, final=True)
    print(f"[train] 完成，adapter 在 {args.out}")
    return 0

def _save_adapter(model, tok, out_dir: Path, step: int, final: bool = False) -> None:
    name = "final" if final else f"step_{step}"
    path = out_dir / name
    path.mkdir(parents=True, exist_ok=True)
    model.save_pretrained(str(path))
    tok.save_pretrained(str(path))
    (out_dir / "train_state.json").write_text(json.dumps({"last_step": step, "saved_at": time.strftime("%F %T")},
                                                         ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[save] {path}")

def main() -> int:
    parser = argparse.ArgumentParser(description="WT v3 两阶段蒸馏（4090）")
    parser.add_argument("--stage", required=True, choices=["verify", "extract", "train"])
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--student", default="Qwen/Qwen3-1.7B")
    parser.add_argument("--teacher", default="Qwen/Qwen3-14B-AWQ")
    parser.add_argument("--logits", type=Path, default=Path("artifacts/wt_v3/teacher_top16.pt"))
    parser.add_argument("--out", type=Path, default=Path("artifacts/wt_v3/student_lora"))
    parser.add_argument("--max-length", type=int, default=1536)
    parser.add_argument("--batch-size", type=int, default=2)
    parser.add_argument("--grad-accum", type=int, default=8)
    parser.add_argument("--epochs", type=int, default=3)
    parser.add_argument("--lr", type=float, default=1.5e-4)
    parser.add_argument("--lora-r", type=int, default=32)
    parser.add_argument("--log-every", type=int, default=20)
    parser.add_argument("--save-every", type=int, default=0)
    parser.add_argument("--ce-only", action="store_true", help="没有教师软标签时只做加权 CE（门禁仍需通过）")
    args = parser.parse_args()
    return {"verify": stage_verify, "extract": stage_extract, "train": stage_train}[args.stage](args)

if __name__ == "__main__":
    raise SystemExit(main())
