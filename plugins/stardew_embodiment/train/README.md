# train/ · 训练与采集

按「模型 × 云端/本地」分层；旧 v1/v2 脚本全部收在 `legacy/`，不再作为入口。

```
train/
├── common/_paths.py            训练产物默认落点（artifacts/）
├── md/                         MoveDecision
│   ├── common/                 real_env_2d_v3.py + 真机语义链 eval
│   ├── local/                  collect_movedecision_v3.py（本机采集）
│   └── cloud/                  train_movedecision_v3.py（4090 BC+DAgger+ONNX）
├── wt/                         WorldTranslator
│   ├── common/                 eval_wt_v2_gates.py（门禁）
│   ├── local/                  sample_multi_location_wt.py（本机采样）
│   └── cloud/                  train_wt_v2_lora.py + download_modelscope.py
└── legacy/                     v1/v2 脚本、旧 cloud_4090_setup.sh、旧启动脚本
```

## 常用命令

```powershell
# 本机采集 MD v3（需要 datasets/real_world/maps + mines）
runtime\311\python.exe train\md\local\collect_movedecision_v3.py --episodes-per-scenario 60

# 云端训练 MD v3（4090）
python train/md/cloud/train_movedecision_v3.py --data datasets/movedecision_v3 --epochs 12

# 云端 WT v2 QLoRA
python train/wt/cloud/train_wt_v2_lora.py --base-model Qwen/Qwen3-1.7B \
  --data datasets/wt_v2_sft/train.jsonl --val-data datasets/wt_v2_sft/val.jsonl

# WT v2 门禁
runtime\311\python.exe train\wt\common\eval_wt_v2_gates.py --predictions outputs/wt_r3_gguf.jsonl
```

## 说明

- `common/` 里的脚本被 local/cloud 共用，移动后仍按 `__file__` 往上定位插件根目录。
- `legacy/` 里的 `cloud_4090_setup.sh`、`start_wt_qwen*.sh` 引用已下线的 v1 训练脚本，仅作历史参考。
- 大文件（checkpoints/datasets/llama.cpp）不入库；训练产物按 `common/_paths.py` 落到 `artifacts/`。
