# 星露谷数字人 v2：双层语义规划、6GB 显存本地模型与分层移动重构方案

> 适用仓库：`D:\.Meowlisis\plugins\stardew_embodiment`（Stardew Valley 1.6.15 / SMAPI 4.5.2 / REST 8766）
> 核心目标：保留全部 **52 个 Mod 执行原语**不缩水，把主 LLM 工具面压缩为「高层宏规划 + 复杂交互工具」；本地 6GB 显存友好型 **WorldTranslator v2（Qwen3-1.7B + GBNF 约束解码）** 负责小计划拆解、去向明确/去向不明四态接地、跨图目标指定与简单原语编排；**MoveDecision v3（BC+DAgger ONNX）** 引入 11 通道地图连接点与三层反直线稀释机制，根治超过 6 格 `blocked` 与误踩切图。

---

## 1. 总体架构修正与严格职责边界

```
主 LLM (云端 Qwen3.7-flash · 严格 JSON Schema)
  ├─ 宏 Planner：把当天想法拆成 2–5 个带明确指向的 MacroPlanStep
  │    （例如「去找到小猫并摸摸它」location_hint="unknown"；「去河边钓鱼 5 次」）
  ├─ 复杂交互决策：DialogueBox / ShopMenu / NamingMenu / Festival / CombatAlert 仍由主 LLM 选工具
  └─ 自主第一人称日记 & 长期情绪记忆
        │
        ▼ (1 条 MacroPlanStep)
本地 WorldTranslator v2 (Qwen3-1.7B LoRA + GBNF 约束解码 · ~1.5GB VRAM)
  ├─ 四态去向解析：
  │    1) exact_local_entity      — 当前地图直接命中，转 track_entity
  │    2) cross_map_known_entity  — 实时查询在另一张图，先跨图穿门再 track_entity
  │    3) search_candidates_unknown_location — 去向不明（如找小猫/找 Penny），输出有序候选地点巡检表
  │    4) escalate_to_main_llm    — 缺工具/全部候选落空/复杂界面，立刻升级主 LLM
  ├─ 跨图目的地 + 真实岸边/功能区 + 到达后简单动作原语（fish/harvest/water_crops/interact/sleep...）
  └─ 环境感知压缩摘要（target_accessibility 恒为 "unknown"）
        │
        ▼ (目标地图 + 跨图连接点 + 5–7 格局部前瞻路标)
MoveDecision v3 (BC + DAgger -> <1MB ONNX · 11 通道 21×21 + 8 维 flags)
  ├─ Ch7 局部前瞻路标热力（根治 >6 格失明）
  ├─ Ch8 intended_portal_mask（本次要穿过的门/Warp/矿洞梯子）
  ├─ Ch9 hazard_portal_mask（沿途禁止误踩的非目标 Warp，硬掩码 0 误切图）
  ├─ Ch10 visit_heatmap（近期足迹防震荡）
  └─ 授权破障 / 动态追人 / 局部避障（硬 Action Masking 保证 0 违规破障）
        │
        ▼
SMAPI Mod (Meowlisis.StardewEmbodiment · 52 个执行原语 + 真实世界导出)
```

### 为什么原有架构“不精妙”？
1. **WT 训练目标错位**：4B 模型只学“从 16 个近处物体按 8 个固定 goal 筛列表”，这是 30 行 Python 就能干的活；真正的本地语义层必须做 **自然语言意图 → 跨图真实目的地/候选搜索表/简单动作原语**。
2. **MD >6 格必 blocked 的数学根因**：21×21 自我中心窗口（半径 10 格）+ 3 层 3×3 残差块（有效感受野 ~6–7 格）且无目标方向向量，目标超过 6 格网络直接“失明”。
3. **直线样本稀释 + 连接点盲区**：大地图 80% 步都是无障碍直线，稀释了绕障/窄门/追人梯度；且模型看不到非目标 Warp，极易误踩门口切图。
4. **normalization 补丁掩盖 Schema 缺陷**：必须改用严格 JSON Schema / GBNF 约束解码，不合法输出只记审计日志并拒绝放行。

---

## 2. 核心数据结构 v2 与迁移策略（见 `agent/schemas_v2.py`）

### 2.1 主 LLM 输出 `MacroPlanResponse`（严格 Schema）
- 主 LLM 必须给出明确行动指向（例如说「去找到小猫并摸摸它」而非含糊的「摸小猫」），允许 `target_hint.location_hint = "unknown"`，**严禁主 LLM 编造具体 tile 坐标**。
- 当处于对话/商店/取名/战斗等复杂交互态时，`mode = "complex_ui_action"`，直接通过 `complex_action` 调用对应交互原语。

### 2.2 本地 `WTOutputV2`（6GB 显存 1.7B 约束解码产物）
- 完整保留 v1 字段（`map`, `relevant_objects`, `dynamic_entities_summary`, `environment_summary` 且 `target_accessibility == "unknown"`）向下兼容；
- 新增：`schema_version: 2`、`destination_resolution_mode`（四态枚举）、`semantic_intent`、`destination`（`map_name`, `area_type`, `target_tile`, `entry_portal_id`, `search_candidates[]`）、`move_strategy`、`arrival_action`（`execution_owner: "local_primitive" | "escalate_main_llm"`）、`needs_escalation`。

### 2.3 `MoveDecisionTaskV2`
- 显式携带 `target_portal`（需要踩入的目标连接点）、`avoid_portals[]`（禁止误踩的非目标连接点）、`lookahead_radius: 6`、`fallback_candidates[]` 与 `on_arrival_primitive`。
- **迁移原则**：废除运行时静默 `_normalize_move_task` 修补；畸形 JSON 直接落盘 `logs/raw_llm_audit.jsonl` 并触发严格重试或回退。

---

## 3. 真实数据采集扩展（零造假、零单存档写死）

在 `game_mod/` 中合入 `smapi_ref/WorldExportV2.cs` 提供的 3 个只读接口，补齐现有 87 地图 + 150 矿洞外的全部缺失真值：
1. `GET /world/fishing_spots`：复用 `GameActions.Fishing.cs` 的 `loc.isWaterTile` + `Pathfinder.IsPassable` + `BestCast` / `clearWaterDistance`，导出全游戏真实可抛竿站立格、抛竿朝向与岸边区域簇。
2. `GET /world/npcs_and_pets`：调用 `Utility.getAllCharacters()`、`NPC.currentLocation`、`Pet` 所在地图及当天真实 `NPC.Schedule` 时间点与目的地，支持跨图追踪与去向不明候选排序。
3. `GET /world/special_maps`：导出当前节日 Temp 地图（`Game1.isFestival()`）及危险矿洞层级变体。

---

## 4. 双模型训练优化方案

### 4.1 WT v2：6GB 显存主力 `Qwen3-1.7B` + `Qwen3-4B` Teacher 蒸馏
- **为什么选 Qwen3-1.7B（GGUF Q4_K_M / Q6_K）？**
  - 显存占用仅 **1.4–2.1 GB**，6GB 显卡同时开星露谷本体毫无压力，`llama-server` 配合 GBNF 约束解码单次延迟 80–180ms；
  - 避免 0.6B 在多字段嵌套与跨图候选排序上的漂移；
  - 已下载的 `Qwen3-4B-Instruct-2507` 在云端 4090 / 离线阶段做 **Teacher 口语改写 + 难例合成**，经 100% 物理真值校验后蒸馏给 1.7B（且训练脚本一键兼容 1.7B 与 4B）。
- **6 大真实样本族精确配比（24,000–32,000 条，见 `tools/build_wt_v2_dataset.py`）**：
  1. 跨图地点/岸边功能区接地（25%）：钓鱼岸边、下矿入口、商店/出货箱、农场区域；
  2. 去向明确实体追踪（20%）：当前图 `exact_local_entity` + 跨图 `cross_map_known_entity`；
  3. 去向不明动态搜索与候选回退（20%）：专项训练“去找到小猫摸摸”“去找 Penny 聊天”等 `location_hint="unknown"`，输出有序 `search_candidates[]`；
  4. 简单原语编排与环境感知压缩（15%）：`fish / harvest / water_crops / interact / sleep` 编排 + 异常摘要；
  5. 复杂交互升级判断（10%）：对话选项、商店买卖、给猫取名、节日、战斗 → `escalate_main_llm`；
  6. 困难负样本与抗幻觉对抗（10%）：缺鱼竿、打烊、缺失实体、干扰物体 → 禁止编造 ID/坐标。
- **防过拟合与门禁**：严格按整张地图家族留出（`Forest` 验证 / `Mine`+`Beach` 子簇测试）+ 未见口语句式留出；强制 `use_kernels=False` 彻底解决 `kernels-community/rotary` 崩溃；门禁要求 `JSON 100% / 幻觉 0% / 目的地命中 ≥92% / 四态分类 ≥94% / unknown 100%`。

### 4.2 MD v3：11 通道连接点建模 + 三层反直线稀释（保留 BC + DAgger）
- **网络与输入（见 `train/real_env_2d_v3.py` & `train/train_movedecision_v3.py`）**：
  - 11 通道 21×21（新增 `Ch7` 5–7 格局部前瞻路标、`Ch8` 目标连接点、`Ch9` 禁止误踩的非目标 Warp、`Ch10` 访问足迹热图）+ 8 维 `policy_flags`（含路标与目标归一化方向向量）；
  - 多尺度空洞残差骨干（`dilation=1, 2, 4`）覆盖完整 21×21 视野，导出 ONNX 仍 <1MB、CPU <2ms；
  - 7 大训练场景（新增 `portal_approach_and_enter` 与 `portal_avoidance_transit`）。
- **三层反直线简单样本稀释**：
  1. **轨迹级困难度分层**：按迂回比 `detour_ratio = astar_len / manhattan` 与连接点紧邻度强制锁定 **Easy 15% : Medium 35% : Hard 50%**；
  2. **步级关键帧挖掘与直线下采样**：自动识别转向/邻域有障或非目标 Warp/破障/动态位移帧；连续无障碍直线步按 **75% 概率剔除**（保留帧权重 `0.25x`，关键帧权重 `2.5x`），并输出 `straight_ratio_before → after`；
  3. **DAgger 失败簇聚焦回放**：仅把偏离专家、震荡、误触非目标连接点或卡死前后 ±6 步注入下一轮训练。
- **诚实分层验收**：按 `≤6 格 / 7–20 格 / 21–50 格` 分别统计**纯 MD v3 自主完成率**、**A* 兜底触发率**、**违规破障 (=0)** 与 **误踩非目标连接点 (=0)**。

---

## 5. 双层 Planner 与 Token 账本（见 `agent/planner_v2.py`）

- 宏计划队列写入 `prompt_hint()`（O(1) 内存读取，零轮询）；
- 失败重规划分级：局部路径受阻 → MD v3 重规划/熔断；首推地点找不到人/猫 → WT v2 自动切下一 `search_candidates`（0 主 LLM Token）；全部候选落空/缺工具/触发复杂界面/P0 濒死 → 唤醒主 LLM；
- `TokenLedger` 记录每局真实 `main_llm_calls`、`prompt_tokens`、`completion_tokens` 与旧 52 工具模式（单次 schema 5,178 tok）的真实总消耗对比。

---

## 6. 6 大端到端语义链验收用例（见 `train/eval_e2e_semantic_chain.py`）

严格区分 `program_action_pass`（直接调 Mod 动作）与 `semantic_chain_pass`（完整走通 主LLM→WT v2→跨图连接点→MD v3→原语/升级），全部落盘原始 JSON 审计日志：
1. **去找到小猫并摸摸它（去向不明 → 动态追踪）**：主 LLM 输出 `location_hint="unknown"` → WT v2 解析为当前图追踪或 `[Farm, FarmHouse]` 巡检 → 进图扫到小猫转 `track_entity` → MD v3 避开非目标门追上并执行抚摸。
2. **一句话去钓鱼**：WT v2 从真实 `fishing_spots` 选中 `Beach/Forest` 岸边站立格 → 跨图接力 + MD v3 抵达 → 本地调用 `fish` 原语完成 5 杆，全程主 LLM 调用仅 1 次。
3. **跨图找 Penny & 找不到回退集市**：首站未发现 → WT v2 自动切换 `search_candidates` 下一站并引导“去集市找找”；找到后触发对话界面升级交由主 LLM 聊。
4. **矿洞 → 下层 → 打怪 → 回家睡觉**：主 LLM 一次下发多步宏计划 → 矿洞梯子连接点下层 → `CombatAlert` P0 唤醒主 LLM 决策战斗/吃奶酪 → 宵禁触发回家睡觉写日记。
5. **节日参与**：基于真实 `festival` 状态与 Temp 地图导出进入节日现场，遇到节日菜单升级交主 LLM。
6. **给小猫取名**：触发真实 `NamingMenu`，本地层不擅自填名，立即升级主 LLM 结合人格取名并记入长期记忆。

---

## 7. 分阶段落地计划（对应 `D:\.Meowlisis\plugins\stardew_embodiment`）

| 阶段 | 文件级改动 | 验收命令 / 门禁 | 风险与规避 |
|---|---|---|---|
| **P1 数据与契约** | 合入 `smapi_ref/WorldExportV2.cs` 至 `game_mod/`；落地 `agent/schemas_v2.py`、`tools/build_wt_v2_dataset.py` | `python train/self_test_v2_browser.py`；导出真实 `fishing_spots.json` 与 `npc_and_pet_index.json` | 严禁动坏既有读档/下床/切图逻辑；只新增只读 GET 端点 |
| **P2 双模型训练** | 运行 `build_wt_v2_dataset.py` + `train_wt_v2_lora.py`（Qwen3-1.7B）；运行 `train_movedecision_v3.py`（11 通道 + 反稀释） | WT 留出集 JSON 100% / 幻觉 0% / 目的地 ≥92%；MD v3 21–50 格纯模型自主率 ≥85% 且误踩 Warp = 0 | WT 训练强制 `use_kernels=False` + `ForceSaveCallback`；MD 监控稀释前后直线占比 |
| **P3 双层 Planner 接入** | 接入 `agent/world_translator_v2.py`、`agent/planner_v2.py`，挂接 `llama-server` GBNF 约束解码 | 废除 `_normalize_move_task` 放行，畸形 JSON 100% 写入 `raw_llm_audit.jsonl` | 保留主 LLM 复杂交互工具直连通道，不阉割对话/买菜/取名能力 |
| **P4 真机语义链验收** | 运行 `train/eval_e2e_semantic_chain.py` 跑完 6 大真机用例 | 输出 `semantic_chain_pass` 报告与真实单日 Token 对比账本 | 绝不用“A* 兜底/直调 Mod 动作”冒充语义链通过 |
