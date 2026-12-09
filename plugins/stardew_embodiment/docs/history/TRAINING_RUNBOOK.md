# 星露谷数字人 v2 · 云端训练 Runbook

> 本地**不训练**（用户要求）。本地只负责：真机对接、真实数据采样、离线门禁自检；GPU 训练全部在云端。
> 两个模型：**WorldTranslator v2（Qwen3-1.7B QLoRA）** + **MoveDecision v3（11 通道 CNN → ONNX）**。

---

## 0. 训练前必须已经在本地完成（当前状态）

| 项目 | 产物 | 规模 |
|---|---|---|
| 真实世界导出 | `datasets/real_world/{maps,mines,assets}` | 87 地点 + 150 矿洞 + 252 资源 |
| v2 只读导出 | `fishing_spots.json` / `npcs_and_pets.json` / `world_graph.json` / `special_maps.json` | 394 岸边格 / 39 NPC + 1 宠物 / 283 跨图边 |
| WT v2 数据集 | `datasets/wt_v2_sft/{train,val,test}.jsonl` + `manifest.json` | **已冻结** 24,000（19,200 / 2,400 / 2,400）；147 场景；train 族配比 0.23/0.20/0.21/0.15/0.11/0.10；train 与 val/test 场景重叠 0、地图家族 0 泄漏；gold-as-pred 门禁 5/5 PASS |
| MD v3 数据集 | `datasets/movedecision_v3/*.npz` + `manifest.json` | **已冻结** 2,796 局 / 64,740 步 / 21 分片 / 7 场景 / 236 张真实地图 / 323 个真实连接点 |

上传方式（只传代码 + 数据集，不传 checkpoints / 旧 zip）：

```powershell
Compress-Archive -Path D:\.Meowlisis\plugins\stardew_embodiment -DestinationPath $env:TEMP\stardew_embodiment.zip -Force
```

```bash
mkdir -p /root/autodl-tmp/plugins && cd /root/autodl-tmp/plugins
unzip -q stardew_embodiment.zip && cd stardew_embodiment
```

云端不需要：`stardew_embodiment_plugin.zip`、`checkpoints/`、`datasets/real_world/xnb_raw/`、`game_mod/bin/`。

---

## 1. 环境

```bash
python -m pip install -U pip
pip install -r requirements.txt
# 4090/24G 实测：torch 2.4~2.6 (cu121) + transformers 4.56.x + peft 0.14 + bitsandbytes 0.45
python -c "import torch,transformers,peft,bitsandbytes;print(torch.__version__,transformers.__version__,peft.__version__)"
```

- WT 训练需要 **bf16 + 4bit**：`export BNB_CUDA_VERSION=121`（若 bitsandbytes 报错）。
- MD v3 只要 CPU 也能跑，但放 4090 上是分钟级。

底模（必需，云端下载；本地不下载）：

```bash
# ModelScope（国内快）
pip install modelscope
modelscope download --model Qwen/Qwen3-1.7B --local_dir /root/autodl-tmp/models/Qwen3-1.7B
# 可选 Teacher（只在要做 4B 口语改写时）
modelscope download --model Qwen/Qwen3-4B-Instruct-2507 --local_dir /root/autodl-tmp/models/Qwen3-4B-Instruct-2507
```

训练脚本强制 `use_kernels=False`（规避 `kernels-community/rotary` 崩溃），无需 `--allow-kernels`。

---

## 2. WorldTranslator v2（1.7B QLoRA）

```bash
python train/wt/cloud/train_wt_v2_lora.py \
  --base-model /root/autodl-tmp/models/Qwen3-1.7B \
  --data datasets/wt_v2_sft/train.jsonl \
  --val-data datasets/wt_v2_sft/val.jsonl \
  --out checkpoints/wt_v2_lora \
  --epochs 1 --lr 1e-4 --batch-size 4 --grad-accum 4 --max-length 2560 \
  --save-steps 200 --eval-steps 200 --lora-r 16 --lora-alpha 32 --seed 2026 --resume
```

- 19,200 条 × 1 epoch，4090 约 2.5–4 小时（4bit QLoRA，显存 ~12–16GB）。
- `--save-steps` 会强制 `save_model + save_state`（`ForceSaveCallback`），中途 checkpoint 一定落盘。
- 训练结束会自动用 val 抽 200 条跑门禁并打印报告。

**门禁（必须用模型真实输出，不许自评）**：

```bash
python train/wt/cloud/train_wt_v2_lora.py --eval-only \
  --base-model /root/autodl-tmp/models/Qwen3-1.7B \
  --adapter checkpoints/wt_v2_lora \
  --data datasets/wt_v2_sft/test.jsonl \
  --predictions outputs/wt_v2_test_preds.jsonl

python train/wt/common/eval_wt_v2_gates.py --predictions outputs/wt_v2_test_preds.jsonl \
  --data datasets/wt_v2_sft/test.jsonl --out outputs/wt_v2_test_gate.json
```

阈值（脚本默认值）：JSON 严格解析 100%、幻觉 0、目的地命中 ≥92%、四态准确 ≥94%、
`target_accessibility=="unknown"` 100%；缺 `meta` 白名单判 FAIL（防“无法核验就通过”）。
分组结果看 `groups.family` / `groups.split` / `mode.confusion`。

不达标时的优先动作：① 确认预测走的是约束解码（`json_schema`）；② 看 `mode.confusion` 是否把
`search_candidates` 与 `cross_map` 混了；③ 再补对应 family 的样本，而不是放宽阈值。

---

## 3. MoveDecision v3（11 通道 + 7 场景 + 三层反稀释）

采集（本地或云端 CPU 都行，真实地图碰撞，不依赖游戏在线）：

```bash
python train/md/local/collect_movedecision_v3.py --episodes-per-scenario 400 --out datasets/movedecision_v3
```

训练：

```bash
python train/md/cloud/train_movedecision_v3.py \
  --data datasets/movedecision_v3 \
  --epochs 12 --dagger-rounds 2 \
  --export-onnx checkpoints/movedecision_v3/movedecision_2d.onnx
```

- 三层反直线稀释默认生效：Easy 15 / Medium 35 / Hard 50 分层采样；连续无障碍直线步 75% 丢弃（权重 0.25x）；
  关键决策步 2.5x；DAgger 失败簇前后 ±6 步回放。
- 导出后自动做 ONNXRuntime 加载校验并打印文件大小；>1MB 只告警，用参数量/通道裁剪再压。

分层验收（必须给真实数字）：

```bash
python train/md/cloud/train_movedecision_v3.py --eval-only \
  --export-onnx checkpoints/movedecision_v3/movedecision_2d.onnx --eval-episodes 70
```

门禁：≤6 / 7–20 / 21–50 格分别统计纯模型自主完成率、A* 兜底率、违规破障（=0）、误踩非目标 Warp（=0）；
21–50 格纯模型自主率 ≥85%。

---

## 4. 回传与接回游戏

必须回传：

- `checkpoints/wt_v2_lora/`（adapter + tokenizer + `wt_v2_train_meta.json`）
- `outputs/wt_v2_test_preds.jsonl` + `outputs/wt_v2_test_gate.json`
- `checkpoints/movedecision_v3/movedecision_2d.onnx` + 训练日志
- `datasets/movedecision_v3/manifest.json`、`datasets/wt_v2_sft/manifest.json`

本地接回：

1. WT：把 adapter 合并/量化成 GGUF（Q4_K_M），用 `llama-server` 起在
   `http://127.0.0.1:8089/v1/chat/completions`，`config.yml` 填 `world_translator_url`；
   脚本默认发 `response_format=json_schema`（内部转 GBNF）与 `guided_json`。
2. MD：`config.yml` 填 `movedecision_onnx_path`、`movedecision_mode: hybrid`。

---

## 5. 常见故障

| 现象 | 处理 |
|---|---|
| `kernels-community/rotary` 报错 | 脚本已强制 `use_kernels=False`；仍报则 `pip install -U transformers` |
| bitsandbytes CUDA 不匹配 | `export BNB_CUDA_VERSION=121`，或 `pip install bitsandbytes --upgrade` |
| OOM 24G | 降 `--batch-size 2 --grad-accum 8`，或 `--max-length 2048` |
| 训练 loss 掉但门禁 JSON 解析低 | 检查 chat template 是否为 Qwen3 原生模板；确认推理关闭 thinking |
| ONNX 导出报 `onnxscript` | 用默认 legacy 导出（别开 `dynamo=True`）；`pip install onnxscript` 可选 |
| MD 训练脚本报缺数据集 | 先跑 `collect_movedecision_v3.py` |
