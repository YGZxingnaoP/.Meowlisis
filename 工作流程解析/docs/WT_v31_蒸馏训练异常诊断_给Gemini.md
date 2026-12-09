# WT v3.1 蒸馏训练异常诊断包（给 Gemini 的外部复核用）

> 生成时间：2026-12-09
> 用途：把「云端训练已完成但模型不可用」这件事的完整证据链与待决问题，交给外部模型做独立复核。
> 现状：训练进程已结束，适配器已落盘，**未重跑 dataset、未重跑 Stage A、三个受保护文件未改动**。

---

## 一、一句话问题

Qwen3-1.7B + LoRA 在 WT v3.1 蒸馏任务上训练损失完全正常（teacher-forced CE 0.164–0.170，token 准确率 98.1–98.8%），
但**自由贪心生成的顶层 schema 正确率为 0/20、0/34**；34 条预测里 JSON 合法仅 10 条（29%）。
而验收门槛要求 **JSON 合法率 100%、真实 validate_output 通过率 ≥99.5%**。

---

## 一之二、⚠ 病因已锁定（16:32 实测，非推测）

对 Stage A 教师软标签做逐 token 复核（30 条 train 样本、共 5,352 个 token 位置）：

| 指标 | 实测 | 含义 |
|---|---|---|
| 教师 top-1 **等于**训练目标 token | 3,324 / 5,352 = **62.11%** | 教师有 **38% 的位置在教别的东西** |
| gold token 落在教师 top-16 **内** | 4,678 / 5,352 = **87.41%** | ≈ verify 报的 87.57%，说明该门禁只验"包含"不验"一致" |
| 首 token 教师 top-1 | `{\n`，**300/300** 条，logprob ≈ **-0.01** | 教师 99% 确信要美化 JSON |
| 首 token gold | `{"`，300/300 条，在教师里排第 2–3，logprob ≈ **-5.0** | 两者直接对撞 |

教师真正想输出的字段是 `{"target": ...}` / `"target_name"` / `":":`（带三个空格缩进的美化版），
而训练目标是 `{"schema_version":3,"map":...}`（紧凑版）。

**这与学生自由生成里凭空出现的 `target_entity` / `target_name` / `location_choice` / `action_type` 完全对得上——那不是基座模型瞎编，是 KL 项教出来的。**

结论：
**Stage A 的教师软标签与学生 SFT 目标是两套不同的输出 schema。`loss = 0.7*CE + 0.3*KL` 中，KL 项在约 38% 的 token 位置上教学生写教师的 schema，把模型教成了「教师结构 + gold 内容」的混合体。**

verify 的 87.57% 之所以"通过"，是因为它只检查 gold token 是否落在教师 top-16 内（实测 87.41%），
**并不检查教师 top-1 是否就是 gold**。这是一个假阳性门禁：教师在 38% 的位置上首选完全不同的 token，它依然能拿 87%。

---

## 二、任务与验收门槛

任务：`WorldTranslator v3` 本地语义接地与微规划。输入是
- `macro_step`（主 LLM 下发的单步计划）
- `player_context`（地图/坐标/天气/工具/体力…）
- `world_index_brief`（真实世界紧凑索引）+ 当前地图实体表

输出：**必须是一条严格 JSON**（`WTOutputV3`），顶层键固定为
`schema_version, map, destination_resolution_mode, semantic_intent, destination, move_strategy, arrival_action, relevant_objects, dynamic_entities_summary, environment_summary, needs_escalation`

门禁（`train/wt/common/eval_wt_v31_gates.py`）判定项：

| 项 | 门槛 |
|---|---|
| JSON 合法率 | **== 100%** |
| 真实 `validate_output` 通过率 | ≥ 0.995 |
| `environment_summary.target_accessibility` 覆盖 | == 100%（必须恒为 "unknown"） |
| 12 个动作族 per-family F1 | 0.90–0.95（chop_tree .92 / fish .94 / home_and_escalate .95 …） |
| 21 个本地原语 per-primitive F1 | ≥ 0.88 |
| `search_candidates_unknown_location` 模式 F1 | ≥ 0.90 |
| 升级精确率 / 召回率 | 均 ≥ 0.92 |
| 显式 `location_hint` 服从率 | ≥ 0.98 |
| 关键混淆率 | ≤ 0.01–0.03（如 chop_tree→explore ≤0.02、refill_can→fish ≤0.02） |

任一不满足即 `passed=false`，`failures` 非空。

---

## 三、环境

| 项 | 值 |
|---|---|
| GPU | RTX 4090 24GB（24564 MiB） |
| Python | 3.12.3 |
| torch | 2.8.0+cu128 |
| transformers | 4.57.6 |
| peft | 0.22.0 |
| accelerate | 1.16.0 |
| 学生 | Qwen3-1.7B（bf16） |
| 教师 | Qwen3-14B-AWQ（Stage A 打软标签用） |
| 基座词表 | 学生/教师同 tokenizer，指纹校验通过 |

---

## 四、数据与两阶段流水线

| 阶段 | 状态 | 证据 |
|---|---|---|
| 数据集 | 已完成 | train 25,358 / val 5,438 / test 5,424 |
| Stage A 教师软标签 | 已完成 | `teacher_14b_top16_v31.pt` 426 MB，top-16 logprobs，`max_length=2048` |
| verify | 通过 | 教师 Top-16 对齐命中率 87.57%（门槛 85%），KL 位置对齐通过 |
| Stage B LoRA 训练 | 已完成 | 4,752 个优化步，3 epoch，`final/` 落盘 |
| gates 预测 | **已中止** | 原进程 21–30 s/条 × 5424 条 ≈ 31 小时，且产出已证明无效，已 kill |
| gates 评估 | 未执行 | 因预测中止，`gates_v31_report.json` 未生成 |

已知并已接受的瑕疵：Stage A 前 22,000 条中有 210 条（0.83%）KL 尾部截断，已决定接受。

训练数据形态（抽样 300/300 条一致）：
- `messages = [system, user, assistant]`，assistant 内容是**紧凑 JSON**（无空格），与 `gold` 字段语义一致
- system 提示约 1,121 字符，只写规则（必须输出严格 JSON、只能用真实存在的 map/坐标/ID、按 `target_hint.kind` 选原语等），**不含完整示例 JSON**

---

## 五、训练配置与曲线

| 参数 | 值 |
|---|---|
| LoRA | r=32, alpha=64, dropout=0.05, 7 个 target module（q/k/v/o/gate/up/down） |
| 可训练参数 | 34,865,152（1.99%） |
| batch / grad-accum | 1 / 16（有效 batch 16） |
| max_length | 2560 |
| lr | 1.2e-4，warmup 3%（≈142 步），线性衰减到 0 |
| epochs | 3 |
| optimizer | AdamW, weight_decay=0 |
| 采样 | 按 12 动作族做 WeightedRandomSampler 平衡（explore 0.75 ~ chop_tree 1.35） |
| 损失 | `loss = 0.7*CE + 0.3*KL` |
| CE 加权 | 关键键所在 token 权重 2.5（键：`destination_resolution_mode/map_name/primitive_cmd/execution_owner/required`） |
| KL | 教师 top-16，temperature=2.0，按 `prefix_len-1` 精确对齐 |
| 实测速度 | 3.0 s/step，显存 16.1–16.9 GB |

训练日志（真实）：

```
[train] epoch=0 step=20/4755  loss=3.5030  ce=2.5710 kl=4.7651 lr=1.68e-05
[train] epoch=0 step=140/4755 loss=0.4085  ce=0.2067 kl=1.0553 lr=1.15e-04
[train] epoch=1 step=2720/4755 loss=0.2957 ce=0.1651 kl=0.7094 lr=5.14e-05
[train] epoch=2 step=4520/4755 loss=0.2946 ce=0.1504 kl=0.6781 lr=5.93e-06
[eval] epoch=0 val_ce=0.1536
[eval] epoch=1 val_ce=0.1499
[train] 完成，adapter 在 .../checkpoints/wt_v31_lora
```

（步数 4752 而非 4755：每 epoch 25,358 % 16 = 14 条尾样本未被 step，属预期。）

---

## 六、异常现象（核心证据）

### 6.1 teacher-forced 很好，自由生成崩

用 `final/` 适配器，在 3 条 test 样本上：

| id | prefix 长度 | gold 长度 | teacher-forced CE | token 准确率 |
|---|---|---|---|---|
| chop_tree_173 | 1209 | 161 | 0.1703 | 98.14% |
| chop_tree_174 | 1549 | 159 | 0.1698 | 98.74% |
| chop_tree_175 | 1094 | 164 | 0.1641 | 98.78% |

同样 3 条，贪心生成的结果：

- `chop_tree_173` → `{\n  "target_entity": "chop_tree_173",\n  "location_choice": "exact_local_entity", ...}`（196 token 后正常 EOS，JSON 可解析，但 schema 完全不对）
- `chop_tree_174` → `{\n  "action_type":"exact_local_entity","target_entity_id":null,...`（174 token 后结束，JSON 解析失败）
- `chop_tree_175` → 撑满 **768 token 未出 EOS**，2,883 字符，尾部出现 `...,"environment_summary":{...},"action_type":"` 这类自我嵌套

### 6.2 首个输出 token 就选错

在最后一个 prefix 位置取 argmax：

```
argmax@last = 515  ->  '{\n'
gold 第一个 assistant token = 4913  ->  '{"'
match: False
```

训练目标是紧凑 JSON（`{"schema_version":3,`），模型却优先选 `{\n`（美化 JSON）。**一旦首个 token 偏离，后续整条轨迹崩成另一套 JSON。**

### 6.3 批量预测的实测统计

中止前 `preds_test_v31.jsonl` 共 34 条：

| 指标 | 值 |
|---|---|
| JSON 可解析 | 10 / 34（29%） |
| 顶层 schema 正确（含 `schema_version`+`arrival_action`+`destination_resolution_mode`） | **0 / 34** |
| `raw_text` 中位长度 | 2,769 字符（gold 中位 771） |
| 吞吐 | 21–30 s/条（batch=1、`max_new_tokens=768`、HF `generate`） |

### 6.4 三种解码对照实验（20 条先验样本，10 条来自头部 + 10 条来自中部）

| 解码方式 | JSON 合法 | 顶层 key 完全一致 | 生成均长 |
|---|---|---|---|
| 裸贪心 | 5/20 | **0/20** | 1222 |
| 强制首个 token = `{"`（LogitsProcessor） | 14/20 | **0/20** | 954 |
| 文本预热 `{"schema_version":3,` 后再生成 | 4/20 | **0/20** | 1058 |

三个变体都跑在 `use_cache` 默认开启下；裸贪心另测过 `use_cache=False`，输出与开 cache 完全一致（排除了 KV cache 相关的偶发 bug）。

### 6.5 已排除的原因

| 假设 | 结论 | 依据 |
|---|---|---|
| prompt 被 2048 截断 | 排除 | test 集 prefix token p50=1314、max=1614，未触发截断 |
| 训练目标写错 schema | 排除 | 抽 300 条训练目标，300/300 顶层 key 正确 |
| 训练/推理模板不一致 | 排除 | `render_no_think` 与 `predict_wt_v3.py` 的 `apply_chat_template` 参数逐字相同，且 `ids[:prefix_len] == prefix_ids` 断言在编码时通过 |
| 系统提示里混入旧 schema 示例 | 排除 | 系统提示全文扫描：`target_entity`/`action_type`/`pre_conditions` 出现次数均为 0 |
| 适配器没生效 | 排除 | teacher-forced CE 0.165（未生效时应 >3） |
| PEFT + KV cache bug | 基本排除 | `use_cache=False` 输出完全一致 |
| Stage A 软标签质量问题 | 未发现异常 | verify 87.57% 命中率通过；但**未排除**「教师标签把格式先验带偏」的可能（见 H1） |

---

## 七、关键实现片段

### 7.1 编码（训练用）

```python
def encode_record(tok, messages, max_length):
    full_text   = render_no_think(tok, messages, add_generation_prompt=False)
    prefix_text = render_no_think(tok, messages[:-1], add_generation_prompt=True)
    ids = tok(full_text, return_offsets_mapping=True, truncation=False, add_special_tokens=False)["input_ids"]
    prefix_ids = tok(prefix_text, truncation=False, add_special_tokens=False)["input_ids"]
    prefix_len = len(prefix_ids)
    if ids[:prefix_len] != prefix_ids:
        raise RuntimeError("chat template 前缀与完整文本不一致")
    labels = [-100] * prefix_len + ids[prefix_len:]          # 只在 assistant 段算 loss
    # weights: prefix 段 0.0；assistant 段命中 CRITICAL_KEYS 的权重 2.5，其余 1.0
```

### 7.2 损失

```python
ce = weighted_ce(logits, labels, weights)      # 逐 token 加权交叉熵，只在 assistant 段
kl = aligned_top16_kl(logits, prefix_lens, teacher_ids, teacher_probs, teacher_mask)
loss = (1 - KL_ALPHA) * ce + KL_ALPHA * kl      # KL_ALPHA = 0.30
```

`weighted_ce` 先 `logits[:, :-1]` / `labels[:, 1:]` 做标准 next-token 移位，再按 mask 取行算 CE。

`aligned_top16_kl`：对每条样本取 `s_start = prefix_len-1`，与教师 `logits[start:]`（`start = prefix_len-1`）逐位对齐，`temperature=2.0`。

### 7.3 推理（预测脚本）

```python
messages = rec["messages"][:2]                       # system + user
text = tok.apply_chat_template(messages, tokenize=False,
                               add_generation_prompt=True, enable_thinking=False)
enc = tok(text, return_tensors="pt", truncation=True, max_length=2048, add_special_tokens=False)
out = model.generate(**enc, max_new_tokens=768, do_sample=False,
                     pad_token_id=tok.pad_token_id or tok.eos_token_id)
raw = tok.decode(out[0][enc["input_ids"].shape[1]:], skip_special_tokens=True)
pred = json.loads(raw)                                # 失败即 pred=None
```

模型装载：`AutoModelForCausalLM.from_pretrained(base, torch_dtype=torch.bfloat16)` + `PeftModel.from_pretrained(model, adapter_dir)`，`model.eval()`。

---

## 八、我的怀疑（待外部复核）

**H1 — KL 项在结构歧义位置把 argmax 拉向「教师的美化 JSON 先验」。→ 已证实，见「一之二」节。**
教师首 token 300/300 都是 `{\n` 且 logprob ≈ -0.01；逐 token 上教师 top-1 只有 62.11% 与 gold 一致。
`loss = 0.7*CE + 0.3*KL` 的收敛点不是「复现目标」，而是 CE 与教师分布的几何混合；在结构 token 上 KL 足以翻转 argmax。

**H2 — 98% 的 token 准确率与「100% JSON 合法」门槛在算术上不兼容。**
一条 gold 平均 161 token，0.98^161 ≈ 4%。即便首 token 修好，也只有约 4% 样本能全对；而 JSON 里一个结构 token 错就整条非法。这与实测 0/20 相吻合。
**推论：要么把 token 准确率推到 99.9%+，要么引入语法约束解码兜底。**

**H3 — 训练量不足 / 学习率 schedule 不合适。**
val_ce 从 0.1536 → 0.1499 仍在下降，说明 3 epoch 未收敛；末段 lr 已衰减到 6e-6。可能 1–2 个 epoch 低温续训就能显著压低结构错误率。

**H4 — 需要 JSON 文法约束解码。**
在「100% 合法」这种硬门槛下，纯靠小模型裸生成几乎不可行；可考虑 outlines / lm-format-enforcer / 自写 FSM logits processor，把输出空间限制在 WT schema 的 JSON 文法内。风险是「掩盖模型真实缺陷」，但作为工程兜底是合理的。

**H5 — 升/降级判断：是「必须重训」还是「续训即可」。**
目前证据不足以区分：0/20 的 key 完全一致说明问题不只是首 token（强制首 token 也只到 14/20 的 json 合法、0/20 key 一致）。

---

## 九、需要外部复核回答的问题

1. **机制**：H1（KL 把格式先验带偏）是否成立？如果成立，正确的做法是去掉 KL、还是给结构 token 单独加权、还是把教师标签里的格式 token 屏蔽掉？
2. **算术**：H2 的推理对不对？「100% JSON 合法」这种门槛，业内通常怎么达成（约束解码 vs 训练到极低错误率 vs 两者）？
3. **训练策略**：应该 (a) 从 `final/` 续训 1–2 epoch（lr 2–3e-5）？(b) 去掉 KL 只做 CE 重训？(c) 提高关键/结构 token 权重？(d) 增加 epochs？给出优先级与预期收益。
4. **数据侧**：是否需要在训练目标里显式加入「紧凑 JSON」约束信号（例如把 assistant 内容改成 JSON + 显式 `<|eos|>` 强化，或在 system 里加一句「输出紧凑 JSON，不要换行缩进」）？注意：**不允许重跑 dataset 生成管线，但允许在训练脚本内对现有 25,358 条做变换**。
5. **验证设计**：在不跑 5424 条全量的前提下，怎样用最小成本（例如 100–200 条分层抽样）判断「续训后是否达标」？给出要看的指标与阈值。
6. **附带**：预测脚本目前 batch=1、21–30 s/条。改成 batch=8 左右做贪心批量解码，是否会改变结果（padding + attention_mask 的影响）？

---

## 十、约束（不要建议违反的）

- 不重跑数据集构建（`build_wt_v31_dataset.py`）
- 不重跑意图语料生成（`gen_wt_v31_intents.py`，41,741 条）
- 不重跑 Stage A 教师软标签（426 MB 已完整，0.83% 尾部截断已接受）
- 不改这三个文件：`scripts/tools/build_wt_v31_dataset.py`、`scripts/tools/gen_wt_v31_intents.py`、`agent/grounding/wt_index.py`
- 可以改：训练脚本 `train/wt/cloud/train_wt_v3_distill.py`、推理脚本 `train/wt/cloud/predict_wt_v3.py`、门禁脚本 `train/wt/common/eval_wt_v31_gates.py`
- 现有 `step_500…step_4500` 与 `final/` 都在，续训可以直接从 `final/` 起

---

## 十一、更新版提示词（v2，含实锤证据，优先用这一版）

> v1 的提示词把病因留成了假设；后续实测已把假设变成证据，请用下面这版。

```text
你是 LLM 蒸馏与微调的资深工程师。我已经定位到病因，但需要你独立复核这个判断是否完整，并给出修复方案。以下数据全部是远程实测值。

# 一、任务
给游戏《星露谷》训练一个本地语义接地小模型：输入 macro_step + player_context + world_index_brief，输出一条严格 JSON，顶层键固定为 schema_version / map / destination_resolution_mode / semantic_intent / destination / move_strategy / arrival_action / relevant_objects / dynamic_entities_summary / environment_summary / needs_escalation。
验收门槛：JSON 合法率 == 100%、真实 validate_output 通过率 >= 0.995、12 动作族 F1 在 0.90~0.95、21 原语 F1 >= 0.88、升级 P/R >= 0.92。

# 二、流水线
- 学生 Qwen3-1.7B(bf16) + LoRA(r=32, alpha=64, dropout=0.05, 7 个 target module)，可训练 34.9M
- 教师 Qwen3-14B-AWQ，Stage A 对 25,358 条训练样本打 top-16 logprobs（max_length=2048，426MB）
- 训练数据 messages=[system, user, assistant]，assistant 是**紧凑 JSON**（无空格），与 gold 字段完全一致，抽样 300/300 顶层 key 正确
- 环境：4090 24GB, torch 2.8.0+cu128, transformers 4.57.6, peft 0.22.0
- 训练：batch 1 × grad_accum 16, max_length 2560, lr 1.2e-4, warmup 3%, 线性衰减到 0, 3 epoch, 共 4752 优化步，3.0 s/step
- 损失：loss = 0.7*CE + 0.3*KL；CE 只在 assistant 段，关键键 token 权重 2.5；KL 是教师 top-16、temperature=2.0、按 prefix_len-1 逐位对齐
- 结果：loss 3.503 -> 0.295，val_ce 0.1536 -> 0.1499（仍在降）

# 三、症状
teacher-forced 很好：3 条 test 样本 CE=0.170/0.170/0.164，token 准确率 98.1%/98.7%/98.8%。
但自由贪心生成完全崩：
- 34 条预测里 JSON 可解析 10 条(29%)，顶层 schema 正确 0 条
- 首 token 上模型 argmax = '{\n'，而 gold 是 '{"'
- 生成里出现 target_entity / target_name / location_choice / action_type 等 gold 完全没有的字段
- 20 条对照实验：裸贪心 JSON 合法 5/20、强制首 token='{"' 后 14/20、文本预热 '{"schema_version":3,' 后 4/20，**三者顶层 key 完全一致都是 0/20**

# 四、我定位到的病因（关键证据）
我把教师软标签逐 token 和训练目标对了一遍（30 条样本、5352 个位置）：
- 教师 top-1 **等于** gold token：3324/5352 = 62.11%  → 教师有 38% 的位置在教别的东西
- gold token 落在教师 top-16 **内**：4678/5352 = 87.41%
- 首 token：教师 top-1 = '{\n'，300/300 条，logprob ≈ -0.01；gold = '{"'，在教师里只排第 2~3，logprob ≈ -5.0
- 教师实际想写的是 {"target": ...}、"target_name"、带三个空格缩进的美化 JSON

也就是说：**教师软标签和学生 SFT 目标是两套不同的输出 schema**。loss 里的 KL 项在 38% 的位置上把学生往教师的 schema 上拽，最后学成了「教师结构 + gold 内容」的混合体。学生生成里那些凭空字段，正是 KL 教出来的。
另外，原 verify 门禁报的「Top-16 对齐命中率 87.57%」通过，其实只验了 gold 是否落在教师 top-16 内（实测 87.41%），并不验教师 top-1 是否等于 gold —— 是个假阳性门禁。

# 五、约束
- 不重跑数据集构建、不重跑意图语料、不重跑 Stage A 教师软标签（426MB 已完整）
- 可以改训练脚本、推理脚本、门禁脚本；可以在训练脚本内对现有 25,358 条做变换
- final/ 和 step_500~4500 都在，可以从 final/ 续训
- 只有一个 4090，重训 3 epoch 约 4.5 小时，时间成本敏感

# 六、请回答
1. 这个解释完整吗？CE 项权重 0.7 明明指向 gold，为什么 KL 的 0.3 还能把模型带偏？请从 loss 的收敛点（几何混合 p ∝ p_CE^0.7·p_KL^0.3）或训练动力学角度解释，并指出我这个推断里可能错的地方。
2. 修复方案请排序并给预期收益：
   a) KL_ALPHA=0，纯 SFT/CE 重训
   b) 掩码蒸馏：只在「教师 top-1 == gold」的位置计入 KL
   c) 降低 KL_ALPHA 到 0.05~0.1
   d) 修 Stage A 的 prompt 给教师一个 schema 示例后重打标签（被约束禁止，仅评估是否值得破例）
   e) 其他
3. 若走纯 SFT：3 epoch / lr 1.2e-4 是否合适？32 步 warmup、线性衰减到 0 要不要改？关键 token 权重 2.5 还该不该留？要不要加 weight_decay？
4. 从当前被污染的 final/ 续训（1~2 epoch 低温）和大不了从头纯 SFT 重训，哪个更可靠？被 KL 带偏的权重是否「可洗回」？
5. 「JSON 合法率 100%」这种硬门槛，纯 SFT 一个 1.7B 能否达到？是否必须引入 JSON 文法约束解码（outlines / lm-format-enforcer / 自写 FSM logits processor）？如果必须，给出最轻量的实现建议。
6. verify 门禁应该改成什么指标才不会被教师带偏？（top-1 一致率？KL 上限？还是直接看学生侧小样本验收？）
7. 用 100~200 条分层抽样做验收集，要盯哪 3 个指标、阈值定多少，才能在不跑 5424 条全量的情况下判断「可以进全量门禁」？

请按「复核我的归因 → 修复方案排序 → 具体超参与代码改法 → 验证设计」四段回答，要具体，不要泛泛而谈。
```

