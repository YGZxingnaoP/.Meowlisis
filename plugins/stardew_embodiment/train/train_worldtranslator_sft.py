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
from peft import LoraConfig, get_peft_model
from transformers import AutoModelForCausalLM, AutoTokenizer, BitsAndBytesConfig, TrainerCallback
from trl import SFTConfig, SFTTrainer


class ForceSaveCallback(TrainerCallback):
    """不依赖 Trainer 内部 save_strategy 的兜底：每 N 个 optimizer step 强制落盘。"""

    def __init__(self, steps: int) -> None:
        self.steps = max(1, int(steps))

    def on_step_end(self, args, state, control, **kwargs):
        if state.global_step > 0 and state.global_step % self.steps == 0:
            control.should_save = True
        return control


def train_sft(
    dataset_path: Path,
    output_dir: Path,
    val_dataset_path: Path | None = None,
    base_model: str = "Qwen/Qwen3-1.7B",
    lora_r: int = 16,
    epochs: int = 1,
    learning_rate: float = 1e-4,
    use_qlora: bool = True,
    batch_size: int = 4,
    grad_accum: int = 4,
    max_length: int = 3072,
    use_gradient_checkpointing: bool = False,
    max_steps: int = -1,
    resume_from_checkpoint: str = "",
) -> None:
    tokenizer = AutoTokenizer.from_pretrained(base_model, trust_remote_code=False)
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
        device_map="auto" if use_qlora else {"": 0},
        trust_remote_code=False,
        use_kernels=False,
        attn_implementation="sdpa",
    )

    peft_config = LoraConfig(
        r=lora_r,
        lora_alpha=lora_r * 2,
        lora_dropout=0.10,  # 提升 dropout 防止 2B 模型死记坐标与模板
        bias="none",
        task_type="CAUSAL_LM",
        target_modules=["q_proj", "k_proj", "v_proj", "o_proj", "gate_proj", "up_proj", "down_proj"],
    )

    # 显式挂 LoRA，避免 Trainer 在量化模型上漏挂 adapter 导致全参数训练/OOM。
    model = get_peft_model(model, peft_config)
    model.print_trainable_parameters()

    if val_dataset_path is not None and val_dataset_path.exists():
        # 严格按地点留出验证集（如 Forest），彻底杜绝随机切分造成同地图泄露！
        train_ds = load_dataset("json", data_files=str(dataset_path), split="train")
        eval_ds = load_dataset("json", data_files=str(val_dataset_path), split="train")
    else:
        raw_ds = load_dataset("json", data_files=str(dataset_path), split="train")
        split = raw_ds.train_test_split(test_size=0.05, seed=42)
        train_ds, eval_ds = split["train"], split["test"]
    train_ds = train_ds.select_columns(["messages"])
    eval_ds = eval_ds.select_columns(["messages"])

    sft_args = SFTConfig(
        output_dir=str(output_dir),
        num_train_epochs=epochs,  # 严禁在模板化数据上盲跑 3 个 epoch！默认 1 epoch 即可
        max_steps=max_steps,
        per_device_train_batch_size=batch_size,
        gradient_accumulation_steps=grad_accum,
        learning_rate=learning_rate,  # 1e-4 防 loss 40 步砸穿死背模板
        weight_decay=0.05,
        lr_scheduler_type="cosine",
        warmup_steps=10,
        bf16=True,
        gradient_checkpointing=use_gradient_checkpointing,
        optim="paged_adamw_8bit" if use_qlora else "adamw_torch_fused",
        dataset_text_field=None,
        logging_steps=10,
        eval_strategy="steps",
        eval_steps=50,
        save_strategy="steps",
        save_steps=50,
        save_total_limit=3,
        load_best_model_at_end=True,
        metric_for_best_model="eval_loss",
        greater_is_better=False,
        max_length=max_length,
    )

    trainer = SFTTrainer(
        model=model,
        args=sft_args,
        train_dataset=train_ds,
        eval_dataset=eval_ds,
        processing_class=tokenizer,
        callbacks=[ForceSaveCallback(50)],
    )
    print(
        f"save_strategy={trainer.args.save_strategy} save_steps={trainer.args.save_steps} "
        f"eval_steps={trainer.args.eval_steps} train_rows={len(train_ds)} eval_rows={len(eval_ds)}",
        flush=True,
    )
    trainer.train(resume_from_checkpoint=resume_from_checkpoint or None)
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

    if predictions_path is None or not predictions_path.exists():
        raise SystemExit(
            "拒绝用 ground-truth 自评：必须提供 --predictions（模型真实输出 JSONL），"
            "否则四项门禁没有意义。"
        )
    rows = [json.loads(line) for line in dataset_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    preds = [line for line in predictions_path.read_text(encoding="utf-8").splitlines() if line.strip()]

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
    parser.add_argument("--data", type=Path, default=Path("datasets/real_world/wt/train.jsonl"))
    parser.add_argument("--val-data", type=Path, default=Path("datasets/real_world/wt/val_holdout_forest.jsonl"))
    parser.add_argument("--out", type=Path, default=Path("checkpoints/worldtranslator_lora"))
    parser.add_argument("--base-model", type=str, default="Qwen/Qwen3-1.7B")
    parser.add_argument("--epochs", type=int, default=1)
    parser.add_argument("--lr", type=float, default=1e-4)
    parser.add_argument("--batch-size", type=int, default=4)
    parser.add_argument("--grad-accum", type=int, default=4)
    parser.add_argument("--max-length", type=int, default=3072)
    parser.add_argument("--gradient-checkpointing", action="store_true",
                        help="省显存但更慢；24G 上默认关闭以榨速度")
    parser.add_argument("--bf16-lora", action="store_true",
                        help="不用 4bit QLoRA，直接 bf16 全精度 LoRA；4090 24G 更快")
    parser.add_argument("--max-steps", type=int, default=-1,
                        help="只跑指定步数，用于测速/短跑")
    parser.add_argument("--resume", type=str, default="",
                        help="从某个 checkpoint-* 目录继续训练")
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
        batch_size=args.batch_size,
        grad_accum=args.grad_accum,
        max_length=args.max_length,
        use_gradient_checkpointing=args.gradient_checkpointing,
        use_qlora=not args.bf16_lora,
        max_steps=args.max_steps,
        resume_from_checkpoint=args.resume,
    )
    print("训练完成。验收必须用模型真实输出：")
    print(f"  --eval-only --data {args.val_data} --predictions <模型输出.jsonl>")
