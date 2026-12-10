# WT v3 清理与训练手册

> **状态：历史文档。** 本文是 v3 时期的清理与训练记录，其中提到的
> `build_wt_v3_dataset.py`、`gen_wt_v3_intents.py`、`eval_wt_v3_gates.py`、
> `run_v3_gpu.sh`、`grounding/wt_reference.py` 均已在 v3.1 清理中删除。
> 现行入口：
> - 训练/门禁 → `train/wt/cloud/train_wt_v3_distill.py`、`train/wt/common/eval_wt_v31_gates.py`
> - 数据管线 → `scripts/tools/build_wt_v31_dataset.py`、`scripts/tools/gen_wt_v31_intents.py`
> - 本次训练结果与复现命令 → `checkpoints/wt_v31_lora_cloud/README.md`

## 1. 已删除的兜底与静默改写

| 位置 | 删除内容 | 原因 |
| --- | --- | --- |
| `agent/grounding/wt_service.py` | `_repair_output`（约 190 行）、`_intent_guard`、三条 `fallback_*`、无模型时的 `deterministic` 路径 | 把模型错误改“合法”、把失败换成规则接地，训练欠拟合永远看不见 |
| `agent/grounding/wt_anchor.py` | 整个 `anchor_location_hint` | 事后改写 `map_name/target_tile/move_strategy`；现改为“与主 LLM 明确地点不一致即拒收” |
| `agent/control/controller.py` | `pet`/`home` 短路、`tool_call` 任意工具直调、`interact_tile` 坐标直调、时间窗静默跳过 | 绕过 WT 单入口 / 越权 / 静默丢步 |
| `agent/control/ctl_tasks.py` | `_execute_home`、`_clear_backpack`、WT 失败后“继续本地执行” | 回家/整理与 WT 并列的第二套决策 |
| `agent/execution/exec_primitives.py` | `explore → clear_area(include_trees=True)`、空 item 全背包发货、`tidy_backpack→store_items`、宠物 3 连重试、钓点失败自动换点 | 偷换动作、动作放大、重试掩盖失败 |
| `agent/execution/exec_base.py` | `_walk_to` 的 `move_to` A* 兜底、`_apply_owner` 把失败改成 `ok=True` | 走路绕过 MoveDecision；失败被包装成成功 |
| `agent/memory_manager.py` | 模板日记、`_safe_read_json` 吞异常、`notebook_pending/apply_todo_ops` 空桩 | 伪造角色日记、记忆损坏静默清空、假待办 |
| `agent/control/ctl_ui.py` | ShippingMenu 空输出自动 `close_menu`、选择题默认选 0 | 不可逆操作被本地代做 |
| `agent/grounding/wt_reference.py` | 仅保留为**离线 gold 生成器**，运行时不再调用 | 规则接地只能用于造数据 |

## 2. 现在唯一的运行时链路

```
主 LLM MacroPlanStep(target_hint.kind ∈ 19 类)
  → WT v3（Qwen3-1.7B + GBNF）严格 JSON
  → validate_output 只读校验（地图/实体/坐标/工具/kind↔primitive）
      不通过 → 写 raw audit + 抛 WTRejectedError → 控制器升级主 LLM（不执行）
      通过   → bind_live_coordinates 只补实时坐标 → executor
```

## 3. 数据链路（v3）

1. `scripts/tools/wt_scenario_catalog.py`：把节日、剧情任务、社区中心献祭、传说鱼、矿层、
   作物/牲畜等真实玩法整理成 250+ 条“情境”，并映射到 12 个动作族。
2. `scripts/tools/gen_wt_v3_intents.py`：云端 30B 按 动作族 × 情境 × 15 种语气 × 真实 39 个村民名
   生成自然口语意图，严格校验/去重后落盘 `datasets/wt_v3_intents/<family>.jsonl`。
3. `scripts/tools/build_wt_v3_dataset.py`：12 族均衡采样，用真实地图/物体/岸边生成 Oracle gold，
   逐条跑 `validate_output`，按地图家族 + 序号切 train/val/test，manifest 记录族配额、唯一意图数、escalate 数。
4. 训练：`train/wt/cloud/train_wt_v3_distill.py`（Stage A 软标签 / Stage B LoRA）。
5. 门禁：`predict_wt_v3.py` 产出预测，`eval_wt_v3_gates.py` 跑 12 族木桶 F1 与混淆红线。

## 3.1 训练完怎么接回插件

1. 合并 LoRA 并导出 GGUF（Q4_K_M）：
   ```bash
   python -c "from peft import PeftModel; from transformers import AutoModelForCausalLM; \
   m=AutoModelForCausalLM.from_pretrained('<student>'); PeftModel.from_pretrained(m,'<adapter>').merge_and_unload()\
   .save_pretrained('artifacts/wt_v3_merged')"
   # 再用 llama.cpp convert_hf_to_gguf.py + llama-quantize 转 Q4_K_M
   ```
2. 起服务（二选一）：
   - llama-server：`llama-server -m wt_v3.Q4_K_M.gguf --port 8089 -ngl 99 --jinja`
     （插件请求里带 `response_format=json_schema`，新版 llama-server 会转 GBNF 约束）
   - `tools/wt_server.py`（已修 v3：`--base <学生目录> --adapter <adapter> --4bit`，或 GGUF+LoRA）
3. 插件配置：`world_translator_url=http://127.0.0.1:8089/v1/chat/completions`，
   `movedecision_onnx_path=checkpoints/movedecision_v3/movedecision_2d.onnx`（不配则拒绝走路）。

## 4. 云端目录（AutoDL）

```
/root/autodl-tmp/meowlisis_v3/
├─ models/            Qwen3-1.7B、Qwen3-30B-A3B-AWQ
├─ code/plugin/       插件 Python 快照（数据集/训练/评测脚本）
├─ datasets/
│  ├─ real_world/     SMAPI 导出的真实地图（1.6.15）
│  ├─ wt_v3_intents/  LLM 生成的意图语料
│  └─ wt_v3_sft/      train/val/test + manifest
├─ checkpoints/       LoRA / 预测 / 门禁报告
├─ logs/
├─ scripts/           download_teacher.sh、run_v3_gpu.sh
└─ legacy/            旧 v2 产物（仅存档）
```

GPU 模式一条命令（实例切到带卡后）：

```bash
bash /root/autodl-tmp/meowlisis_v3/scripts/run_v3_gpu.sh intents   # 起 vLLM + 生成意图
bash /root/autodl-tmp/meowlisis_v3/scripts/run_v3_gpu.sh dataset   # 构建 30k 数据集
bash /root/autodl-tmp/meowlisis_v3/scripts/run_v3_gpu.sh train     # 1.7B LoRA（CE-only 起步）
bash /root/autodl-tmp/meowlisis_v3/scripts/run_v3_gpu.sh predict
bash /root/autodl-tmp/meowlisis_v3/scripts/run_v3_gpu.sh gates
```

## 5. 时间与显存估算（单卡 4090 24GB）

| 步骤 | 估算 | 说明 |
| --- | --- | --- |
| 下载 Qwen3-30B-A3B-AWQ（约 16GB） | 已完成 | 无卡模式约 30 分钟 |
| 生成 3.6 万条意图 | 45–90 分钟 | vLLM 批处理，30B MoE 激活 3B，10 并发 |
| 构建 3 万条数据集 | 2–3 分钟 | 实测 600 条 / 45s / 4 进程，8 进程约 2 分钟 |
| Stage B CE 训练（3 epoch） | 40–70 分钟 | 1.7B bf16 + LoRA，seq 1536，batch 2×8 |
| 预测 1.5k test + 门禁 | 15–30 分钟 | 贪心解码 |
| Stage A Top-16 软标签（可选） | +40–80 分钟 | 30B 前向 2.4 万条；显存与训练分阶段 |

显存：30B-AWQ 服务约 17–18GB；1.7B 训练约 10–14GB；两者不同时加载。

意图语料全部由云端本地 30B 生成，不调用任何付费 API。

## 6. 门禁（不达标禁止替换线上 GGUF）

- JSON 合法率 100%、幻觉实体/坐标 0、`target_accessibility=="unknown"` 100%；
- 12 个动作族每族 support>0 且 F1 ≥ 族门禁（0.88–0.95）；
- `chop_tree→explore` < 2%、`refill_can→fish` < 2%、`store_items/pet_animal→sleep` < 1–2%。
