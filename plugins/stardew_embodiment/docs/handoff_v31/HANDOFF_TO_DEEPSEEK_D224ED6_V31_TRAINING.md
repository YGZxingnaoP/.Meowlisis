# YGZxingnaoP/.Meowlisis（commit `d224ed6`）复查、Wiki 数据方案评审与 WT v3.1 全面训练交接方案

> **交接对象**：DeepSeek / 后续训练执行工程师  
> **核查基线**：`YGZxingnaoP/.Meowlisis` 最新提交 `d224ed6`（`update-261208`）+ `plugins/stardew_embodiment/docs/V3_WIKI_DATA_PLAN.md`  
> **核心结论**：`d224ed6` 的**运行时清理做得非常扎实**，已兑现废除 WT 静默后处理与单入口红线；但**训练管线与 Wiki 抓取方案存在 8 处硬伤与严重覆盖盲区**。若现在直接上 4090 训，模型要么因 `enable_thinking` / `top16_kl` 错位直接训崩，要么陷入“只看 `target_hint.kind` 抄捷径、9 个原语与 7 种 kind 样本为 0、上线被 `validate_output` 大面积拒收”的假高分陷阱。**必须先按本文修完 v3.1 训练管线，再启动 GPU 重训。**

---

## 一、`d224ed6` 运行时改造验收

1. **已彻底达标（保留勿回退）**：
   - `wt_service.py` 已完整删除 190 行 `_repair_output`、`_intent_guard` 与 `deterministic` 假装模型路径；`validate_output()` 为严格只读校验，`bind_live_coordinates()` 仅补实时物理坐标。
   - `wt_anchor.py` 事后改写、`controller.py` 的 `pet/home` 短路、`exec_primitives.py` 的 `explore→clear_area(include_trees=True)`、`ctl_ui.py` 发货箱自动关闭、`memory_manager.py` 模板日记均已清理。
   - `wt_taxonomy.py` 已建立 19 种 `VALID_TARGET_KINDS`、21 种 `LOCAL_PRIMITIVES`、12 动作族单一真值口径。
2. **唯一残留运行侧小缺陷**：
   - `tools/wt_server.py` L156–L168：`constrained` 硬编码为 `False` 且缺字段时隐式二次重试。正式部署请走 `llama-server --jinja`（真实 GBNF 约束）或给 `wt_server.py` 接入 `LlamaGrammar.from_json_schema`。

---

## 二、对 `V3_WIKI_DATA_PLAN.md` 的逐项裁决

### 2.1 对待确认 4 个问题的明确答复
1. **Wiki 只用于语料/情境、gold 由真实地图 Oracle 生成**：**有条件接受**——必须加上「情境↔世界状态强绑定」，禁止把“春季雨天煤矿森林钓鲶鱼”随机配给“晴天农场池塘”。
2. **抓 5260 页全量 vs 核心页**：**坚决不抓 5260 页**。首轮已吃 HTTP 567 限流且多为家具页；本地 1.6.15 `Data__*.json` 比 Wiki 更权威完整，只需保留 `extract_game_facts.py` + `wiki_core_titles.txt`（≤85 页）补中文别名/节日/任务表达。
3. **模组/同人内容**：**严格过滤**，避免非原版实体诱发幻觉。
4. **攻略式细节（如“去玛妮房间找短裤”）**：无法由现有 21 个本地原语完成的攻略任务，一律归入 **`escalate_to_main_llm` 升级样本集**，禁止塞进普通 `npc_interact` 污染边界。

### 2.2 原方案 3 个隐蔽逻辑缺陷
- 第 2 节实测限流 1.5–3h，第 3 节仍要求“≥5000 页 / 800 万字”，第 8 节仍估时 15–25 分钟，内部自相矛盾；
- 与本地权威 `Data__*.json` 重复造轮子；
- 未打破捷径学习前，单靠把口语写华丽无法提升 WT 真实接地能力。

---

## 三、`d224ed6` 训练管线 8 大致命漏洞（附行号实证）

1. **【P0 阻断】`enable_thinking=False` 漏传**：`train_wt_v3_distill.py` L47–48 与 `predict_wt_v3.py` L50 均忘传 `enable_thinking=False`，与线上 `wt_server.py` L67 / `wt_service.py` L355 模板错位，评测遇 `<think>` 直接解析失败。
2. **【P0 阻断】`top16_kl` 序列索引错位 + `run_v3_gpu.sh` 默认 `--ce-only`**：Stage A 从 `prefix_len - 1` 存 assistant 段 logits，但 Stage B L299 把学生从 index 0（System Prompt 开头）开始的整句 logits 传给 `top16_kl`，开启蒸馏会直接把模型训炸。
3. **【P0 覆盲】21 原语缺 9 个、19 种 `kind` 缺 7 种**：`plant_seeds / till_area / enter_mine / descend_mine / use_tool / collect_forage / tidy_backpack` 全为 0 条（`crop_work` 99% 只产 `harvest`）；`forage / animal / mine / machine / tv / shop / festival` 全部 0 条。
4. **【P0 覆盲】缺 `search_candidates_unknown_location`（0 条）且从不注入 `location_hint`**：训练集从未出现未知位置多候选巡检，也从未训练遵守或拒收主 LLM 的具体 `location_hint`。
5. **【P0 架构】捷径学习陷阱**：`target_hint.kind` 与输出原语 1:1 死绑定且 `relevant_objects / dynamic_entities_summary` 全硬编码 `[]`，1.7B 模型只看 `kind` 即可压低 loss，根本不读 `intent_text`。
6. **【P1 覆盲】负样本与升级样本残缺**：缺工具仅砍树 8%（缺镐/鱼竿/水壶=0），`money/energy/health/free_slots/is_festival` 全为死常量，`home_and_escalate` 几乎 100% 产出 `sleep`。
7. **【P1 数据质量】`FAMILY_KEYWORDS` 死词表误杀间接口语 + 情境/状态脱节**：`gen_wt_v3_intents.py` L154 删光无关键词间接表达；随机采样天气/地图与意图前提冲突。
8. **【P1 门禁】切分泄露 + 门禁未调用真实 `validate_output()`**：`split_of` 用洗牌后行号 `idx` 假装短语聚类；`predict_wt_v3.py` / `eval_wt_v3_gates.py` 未调用 `WorldTranslatorV3Service.validate_output()`，漏检坐标越界、工具校验与 `location_hint` 冲突。

---

## 四、WT v3.1 全面训练升级方案（RTX 4090 24GB）

- **36,000 条全维度均衡集**：19 种 `kind` + 21 种 `primitive_cmd` + 4 种 `destination_resolution_mode`（含 ≥10% 未知位置多候选巡检）+ 30% 可达显式 `location_hint` + 5% 不可达冲突升级 + 15–18% 边界升级集（4 类缺工具、shop/festival、满包、低体力、攻略复杂任务）+ 25% 真实非空 `relevant_objects` 快照引用。
- **打破捷径**：同一 `kind` 下靠 `intent_text` 语义分流（`crop` 4 原语、`mine` 2 原语、`chest` 2 原语），强迫 1.7B 真正阅读自然口语与上下文。
- **真·两阶段解耦蒸馏**：全链路强制 `enable_thinking=False`；Stage A 用同词表 `Qwen/Qwen3-14B-AWQ` 离线提取 assistant 段 Top-16 软标签；Stage B 修复 `prefix_len - 1` 切片对齐后执行 `0.70 * weighted_ce(关键字段 2.5x) + 0.30 * aligned_top16_kl(T=2.0)`。
- **v3.1 双重硬门禁**：
  1. 真实 `WorldTranslatorV3Service.validate_output()` 通过率 ≥ 99.5%、JSON 合法率 100%、幻觉 = 0；
  2. 12 动作族 F1 ≥ 0.90–0.95、**21 个原语全部 support > 0 且单项 F1 ≥ 0.88**、`search_candidates_unknown_location` F1 ≥ 0.90、升级 Precision/Recall ≥ 0.92、显式 `location_hint` 服从率 ≥ 98%。

---

## 五、致 DeepSeek 的 6 条 v3.1 强制红线

1. **立即停止 5260 页全量抓 Wiki**，改用本地 `Data__*.json` + `wiki_core_titles.txt`（≤85 页）。
2. **先修 `enable_thinking=False` 与 `top16_kl` 的 `prefix_len - 1` 错位 Bug** 并跑通单元测试，再启动 GPU；禁止默认 `--ce-only` 跳过强师蒸馏。
3. **补齐全部 19 种 kind、21 种原语、4 种解析模式与显式 `location_hint`**，`manifest.json` 任一原语为 0 直接报错中止。
4. **移除 `FAMILY_KEYWORDS` 死词表，强绑定情境与输入世界状态**（天气/地图/工具一致）。
5. **按 `scenario_id / phrase_cluster` 哈希分组切分防泄露**，禁用 `idx % 10`。
6. **门禁必须调用真实 `validate_output()` 并验收 21 原语与升级召回**，未全绿禁止导出替换本地 GGUF。
