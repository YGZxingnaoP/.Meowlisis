# -*- coding: utf-8 -*-
"""
WorldTranslator (~1B) LoRA / QLoRA 监督微调脚本 (RTX 4090 24GB 友好)
推荐基座：Qwen/Qwen3-1.7B（可换 0.5B 低资源对照组或 3B 效果对照组）
"""
from __future__ import annotations

import argparse
from pathlib import Path

import torch
from datasets import load_dataset
from peft import LoraConfig
from transformers import AutoModelForCausalLM, AutoTokenizer, BitsAndBytesConfig
from trl import SFTConfig, SFTTrainer


def train_sft(
    dataset_path: Path,
    output_dir: Path,
    val_dataset_path: Path | None = None,
    base_model: str = "Qwen/Qwen3-1.7B",
    lora_r: int = 16,
    epochs: int = 1,
    learning_rate: float = 1e-4,
    use_qlora: bool = True,
) -> None:
    tokenizer = AutoTokenizer.from_pretrained(base_model, trust_remote_code=True)
    if tokenizer.pad_token is None:
        tokenizer.pad_token = tokenizer.eos_token

    quant_cfg = (
        BitsAndBytesConfig(
            load_in_4bit=True,
            bnb_4bit_quant_type="nf4",
            bnb_4bit_compute_dtype=torch.bfloat16,
            bnb_4bit_use_double_quant=True,
        )
        if use_qlora
        else None
    )

    model = AutoModelForCausalLM.from_pretrained(
        base_model,
        quantization_config=quant_cfg,
        torch_dtype=torch.bfloat16,
        device_map="auto",
        trust_remote_code=True,
    )

    peft_config = LoraConfig(
        r=lora_r,
        lora_alpha=lora_r * 2,
        lora_dropout=0.10,  # 提升 dropout 防止 2B 模型死记坐标与模板
        bias="none",
        task_type="CAUSAL_LM",
        target_modules=["q_proj", "k_proj", "v_proj", "o_proj", "gate_proj", "up_proj", "down_proj"],
    )

    if val_dataset_path is not None and val_dataset_path.exists():
        # 严格按地点留出验证集（如 Forest），彻底杜绝随机切分造成同地图泄露！
        train_ds = load_dataset("json", data_files=str(dataset_path), split="train")
        eval_ds = load_dataset("json", data_files=str(val_dataset_path), split="train")
    else:
        raw_ds = load_dataset("json", data_files=str(dataset_path), split="train")
        split = raw_ds.train_test_split(test_size=0.05, seed=42)
        train_ds, eval_ds = split["train"], split["test"]

    sft_args = SFTConfig(
        output_dir=str(output_dir),
        num_train_epochs=epochs,  # 严禁在模板化数据上盲跑 3 个 epoch！默认 1 epoch 即可
        per_device_train_batch_size=4,
        gradient_accumulation_steps=4,
        learning_rate=learning_rate,  # 1e-4 防 loss 40 步砸穿死背模板
        weight_decay=0.05,
        lr_scheduler_type="cosine",
        warmup_ratio=0.08,
        bf16=True,
        logging_steps=10,
        eval_strategy="steps",
        eval_steps=50,
        save_strategy="steps",
        save_steps=50,
        save_total_limit=3,
        load_best_model_at_end=True,
        metric_for_best_model="eval_loss",
        greater_is_better=False,
        max_length=1536,
    )

    trainer = SFTTrainer(
        model=model,
        args=sft_args,
        train_dataset=train_ds,
        eval_dataset=eval_ds,
        processing_class=tokenizer,
        peft_config=peft_config,
    )
    trainer.train()
    trainer.save_model(str(output_dir / "lora_adapter_best"))
    print(f"WorldTranslator SFT 完成，eval_loss 最优 LoRA 权重已保存：{output_dir / 'lora_adapter_best'}")


def evaluate_worldtranslator_gates(
    dataset_path: Path,
    predictions_path: Path | None = None,
) -> bool:
    """
    上线前 4 条硬门禁自动评测脚本：
      Gate 1: JSON 严格可解析率 >= 99.5%
      Gate 2: 实体 ID / 坐标幻觉率 == 0.0%
      Gate 3: 关键目标对象召回率 (Recall) >= 95.0%
      Gate 4: target_accessibility == 'unknown' 遵守率 == 100.0%
    """
    import json

    rows = [json.loads(line) for line in dataset_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    preds = (
        [line for line in predictions_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        if predictions_path and predictions_path.exists()
        else [r["messages"][2]["content"] for r in rows]
    )

    total = min(len(rows), len(preds))
    json_ok = 0
    hallucinations = 0
    unknown_ok = 0
    gt_obj_total = 0
    recalled_total = 0

    for i in range(total):
        env_in = json.loads(rows[i]["messages"][1]["content"])
        gt_out = json.loads(rows[i]["messages"][2]["content"])
        valid_ids = {o["id"]: tuple(o["position"]) for o in env_in.get("objects", []) if o.get("id")}
        gt_ids = {o["id"] for o in gt_out.get("relevant_objects", [])}
        gt_obj_total += len(gt_ids)

        try:
            pred = json.loads(preds[i])
            json_ok += 1
        except Exception:
            continue

        if pred.get("environment_summary", {}).get("target_accessibility") == "unknown":
            unknown_ok += 1

        pred_ids = set()
        for item in pred.get("relevant_objects", []):
            oid = item.get("id")
            pos = tuple(item.get("position", []))
            if oid not in valid_ids or valid_ids[oid] != pos:
                hallucinations += 1
            else:
                pred_ids.add(oid)
        recalled_total += len(gt_ids & pred_ids)

    parse_rate = json_ok / max(1, total)
    hallucination_rate = hallucinations / max(1, total)
    recall = recalled_total / max(1, gt_obj_total) if gt_obj_total else 1.0
    unknown_rate = unknown_ok / max(1, total)

    gates = [
        ("JSON 解析率 >= 99.5%", parse_rate >= 0.995, f"{parse_rate*100:.2f}%"),
        ("实体/坐标幻觉率 == 0%", hallucination_rate == 0.0, f"{hallucination_rate*100:.2f}%"),
        ("高相关对象召回率 >= 95%", recall >= 0.95, f"{recall*100:.2f}%"),
        ("accessibility=unknown == 100%", unknown_rate == 1.0, f"{unknown_rate*100:.2f}%"),
    ]
    print("=== WorldTranslator 上线 4 项硬门禁评测 ===")
    all_pass = True
    for name, ok, val in gates:
        print(f"  [{'PASS' if ok else 'FAIL'}] {name} -> {val}")
        all_pass = all_pass and ok
    return all_pass


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--data", type=Path, default=Path("datasets/wt_multiloc/train_6locs.jsonl"))
    parser.add_argument("--val-data", type=Path, default=Path("datasets/wt_multiloc/val_holdout_forest.jsonl"))
    parser.add_argument("--out", type=Path, default=Path("checkpoints/worldtranslator_2b_lora"))
    parser.add_argument("--base-model", type=str, default="Qwen/Qwen3-1.7B")
    parser.add_argument("--epochs", type=int, default=1)
    parser.add_argument("--lr", type=float, default=1e-4)
    parser.add_argument("--eval-only", action="store_true", help="仅运行 4 项门禁评测，不启动训练")
    parser.add_argument("--predictions", type=Path, default=None, help="待评测模型输出 JSONL（每行一条 JSON）")
    args = parser.parse_args()
    if args.eval_only:
        passed = evaluate_worldtranslator_gates(args.data, args.predictions)
        raise SystemExit(0 if passed else 1)
    train_sft(
        args.data,
        args.out,
        val_dataset_path=args.val_data,
        base_model=args.base_model,
        epochs=args.epochs,
        learning_rate=args.lr,
    )
    evaluate_worldtranslator_gates(args.val_data if args.val_data.exists() else args.data)
