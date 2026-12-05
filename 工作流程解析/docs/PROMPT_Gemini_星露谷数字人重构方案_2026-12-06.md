# 给 Gemini 的方案编写提示词：星露谷数字人语义层/训练/执行链重构

> 用途：把下面整段交给 Gemini，让它输出可落地的重构方案（不是泛泛建议）。
> 背景：项目要把 LLM 的 52 个游戏动作简化为“一句话语义”，本地模型理解目的地，MoveDecision 负责真实移动；当前实现只完成了局部。

---

你是资深游戏 AI / 机器人学习 / 软件架构工程师。请基于以下**真实现状与问题清单**，为 `D:\.Meowlisis\plugins\stardew_embodiment` 写一份可落地的重构方案。不要重复项目已有的空话，必须给出模块、数据结构、数据采集、训练、验收和文件级改动。

## 1. 项目目标（不可改变）

- LLM 负责高层语义、人格、长期记忆、复杂交互决策。
- WorldTranslator（WT）不是“环境 JSON 压缩器”。它是本地语义模型 / Intent Grounding 层：接收用户自然语言意图 + 真实地图/实体/世界状态，输出可执行的语义结果（意图、目的地、目标区域、目标动作、候选点），再和 MD 协调。JSON 只是载体，不是目标。
- 允许工程上把 WT 拆成 `IntentResolver + EnvironmentGrounding`，但最终必须由本地模型完成“意图 → 游戏语义目的地”，不能把这一步推给主 LLM 或 A* 坐标匹配。
- MoveDecision（MD）负责移动、追踪、局部避障、授权破障、执行基础输入。
- 游戏 Mod 提供真实地图/实体/动作，Python 不猜地图。
- 用户最终要的是：
  1. 一句话“今天去钓鱼吧” → 本地模型理解要去河边/海滩 → 和 MD 协调移动到水边 → 执行钓鱼。
  2. 一句话“去找 Penny” → 知道 Penny 在哪 → 跨图追过去 → 找不到就返回候选地点，引导“去集市找找”。
  3. 不是把 52 个动作逐个交给 LLM；52 个动作仍然全部保留、继续执行，只是改成“到达地点后由本地语义层/执行器调用”，不再每一步都让 LLM 选工具。目标是减少 LLM 调用次数，不是减少/删除动作。
- 禁止针对单个存档/单个 NPC/单个地图写分支；必须用真实导出数据。

## 2. 当前环境与已有资产

- 游戏：Stardew Valley 1.6.15 / SMAPI 4.5.2 / 中文。
- Mod：`Meowlisis.StardewEmbodiment`，REST `127.0.0.1:8766`，52 个动作 + `/step` + `/world/location` + `/world/mine` + `/events` + `/track_npc`。
- 真实数据：
  - 87 个 GameLocation；
  - 120 层普通矿洞；
  - 30 层骷髅洞穴（121–150）；
  - 235 张可用于 MoveDecision 的真实地图；
  - WT 数据：38,130 train / 5,250 val / 5,250 test（但目标定义有问题，见下）。
- MoveDecision：
  - v2 ONNX，235 张真实地图 + 随机障碍 + BC/DAgger；
  - BC 训练集 acc 0.939，DAgger rollout 0.488→0.664；
  - 真实 Farm 短目标可用；6 格以上远目标会 `blocked`；当前靠 `hybrid` 的 A* 兜底。
- WorldTranslator：
  - Qwen3-4B-Instruct-2507 QLoRA；
  - 本地已下载完整 base（7.51GB，3 个 safetensors 均通过 `safe_open` 校验）+ checkpoint-250 adapter（66MB，504 tensors）；
  - 训练用 8000 条子集，checkpoint-50/100/.../250 已存在；
  - 完整 1000 步训练约 40–60 分钟；
  - 语义 eval 曾因 `kernels-community/rotary` 信任错误失败，已尝试 `use_kernels=False`，但尚未拿到真实预测输出。
- 主程序对接：
  - 用主程序 `PluginContext` + `schema_io.ensure_config` 可加载插件；
  - 主 LLM 当前为阿里云 Qwen3.7-flash；
  - 真实决策已能走 `WorldTranslator → 主 LLM JSON → Controller → Mod`；
  - 工具面：旧 `stardew_agent` 52 个 schema = 5,178 tokens；新插件 1 个 schema = 126 tokens，**每次省 97.6%**（Qwen3-0.6B tokenizer 实测）。

## 3. 必须写进方案的所有已遇到问题

### 3.1 语义层缺失（最核心）

- WT 现在只是“当前地图物体筛选器”：
  - 输出 `relevant_objects`（树/石头/作物/NPC），没有 `destination`、`target_area`、`action`；
  - 训练目标只有 8 类：`collect_wood / clear_farm_debris / harvest_crops / mine_ore / forage / sell_items / find_npc / explore_surroundings`；
  - 没有“去钓鱼”“去集市”“去河边”“找某个 NPC”这类意图→目的地样本；
  - 没有真实可钓鱼水面/岸边格数据；
  - 没有 NPC 当前所在地点/日程数据（Mod 内部有 `FindVillager`，但没有只读接口给 Python）。
- 结果：
  - “今天去钓鱼吧”无法变成“去 Beach/Forest 的水边”；
  - “找 Penny”无法自动跨图追踪；
  - 主 LLM 只能自己猜目的地，或者输出不合法 `move_task`。

### 3.2 没有 planner

- 目前一次决策只执行一个动作。
- 不能“一句话 → 去矿洞 → 下 1 层 → 打怪 → 回家 → 睡觉”。
- 主 LLM 每次都要重新看环境、重新决定，调用次数和 token 降不下来。
- `prompt_hint` 里也没有计划队列/当前计划状态。

### 3.3 MoveDecision 的边界与问题

- MD 接口只接受 `MoveDecisionTask`：
  - `action` 只有 `move_to` / `track_entity`；
  - `target` 只有 object/entity + position；
  - 没有“去水边”“去某个区域”“找 NPC”的语义。
- 纯模型在真实 Farm 6 格以上目标会 `blocked`；A* 兜底正常。
- 长距离 NPC 追踪后来加了 `_track_with_astar` + Mod `/track_npc`，但没有接进语义链/控制器；没有“找不到就回退候选地点”的协议。
- 授权破障的 A* 执行已加 `_break_cell`，但没有真机验收。
- `move_task` 被主 LLM 乱写：
  - 真实返回过 `{"action":"interact","target_id":"obj:3:58:676","reason":"..."}`；
  - 也返回过扁平 `{"route":"other_action","action":"sleep"}`；
  - 现在靠 `_normalize_move_task` / 扁平 other_action 兼容兜底，这是**掩盖 schema 缺失**，不是正确设计。

### 3.4 WT 训练本身的问题

- 训练数据是“在真实地图上随机玩家位置 + 最近 16 个物体 + 8 个固定目标”，标签由 Python 规则生成；
- 只教“筛选物体”，没教“意图→目的地/区域/动作”；
- `find_npc` 只处理 nearby entity，不处理跨图、找不到、候选地点；
- 数据没有“钓鱼/集市/河边/节日/矿洞目标层”；
- 4B QLoRA 训练慢、显存/激活问题：无 gradient checkpointing 会 OOM，开了又慢；
- checkpoint 保存曾出现 `save_strategy` 不落盘，后来加 `ForceSaveCallback`；
- eval 脚本曾因 `kernels-community/rotary` 信任错误直接崩；
- 本地 base 已完整，但本地推理还没实际加载测试。

### 3.5 主 LLM JSON 不稳定

- 主 LLM 不严格遵守 `move_task` schema；
- 会自造字段、把动作写成顶层 `action`、把 `interact` 放进 `move_task.action`；
- 需要一个**硬 schema/约束解码/严格反序列化**方案，而不是长期 normalization 补丁。

### 3.6 Mod/游戏执行层已修但仍需记录的问题

- `/load` 原来只登记存档名，`TitleLoader.Tick()` 没被调用；已修。
- 读档后 `isInBed` 被 `Farmer.Update` 每帧写回；已改成真实下床。
- 切图时 `MapManager.apply_location_dump` 保留上一张地图物体，Farm→FarmHouse 污染 27 个物体；已修。
- 刚 Warp/读档后 `movementDirections` 不生效；已加真实碰撞下的逐帧兜底。
- `/step` 会踩到 TouchAction Warp；已禁止。
- `travel_to` / `fight` 在跨图瞬间误报“正在切换场景”失败；已加通用转换，但还没有完整真机回归。
- `pause-option.json` 的 `DirectoryNotFoundException`；已 try/catch。
- `/events` 目前只有 `DayStarted` / `ActionResult` 等部分事件；`CombatAlert` / `VitalsCritical` / `TaskCompleted` / `MilestoneReached` / `DayEnding` 仍有 dead handler 或靠状态派生。
- 动作后地图刷新只对部分命令做了 `reload_current`；不是所有改变地图的动作都覆盖。

### 3.7 数据覆盖缺口

- 只有 87 个 GameLocation + 120 普通矿洞 + 30 骷髅洞穴；
- 缺节日 Temp 地图、危险矿洞、部分姜岛/剧情变体；
- 缺可钓鱼水面/岸边、NPC 当前地点/日程、商店营业时间等真实数据；
- 不能拿“当前测试存档”当训练全集。

### 3.8 测试有效性问题（必须诚实写进方案）

- 之前的“实际玩”是直接调用 Mod 高层动作（`travel_to` / `interact` / `give_gift` / `explore_mine` / `fight` / `sleep`），**绕过了 WT/MD 语义链**；
- WT→MD 只测了“当前地图物体筛选 → A* 到物体旁边”，没有测“意图 → 目的地 → 跨图 → 执行”；
- “链路通了”的说法不能作为语义闭环证据；
- 没有真实的 token 消耗对比（只有 schema token 对比 5178→126）。

## 4. 请输出的方案必须包含

1. **总体架构修正**
   - 明确 LLM / Intent Resolver / WT / MD / Mod 的职责边界；
   - 一句话“去钓鱼”如何变成 `destination + target_area + action`；
   - “找 Penny”如何变成“当前地图追踪 / 跨图 travel / 找不到候选地点”；
   - 不能把 52 个动作重新暴露给 LLM 逐步选择；但 52 个动作必须继续作为执行原语保留，到达地点后由本地执行器调用（钓鱼、交互、用工具、战斗等）。

2. **数据结构/Schema**
   - 给出 `SemanticIntent`、`Destination`、`WT output v2`、`MoveDecisionTask v2` 的完整 JSON 字段；
   - 说明与现有 `WorldTranslatorOutput` / `MoveDecisionTask` 的兼容/迁移方式。

3. **真实数据采集**
   - 如何从 Mod 导出可钓鱼水面/岸边、NPC 当前地点/日程、节日 Temp 地图、危险矿洞；
   - 如何构建“意图→目的地”训练集；
   - 如何保证不针对单存档/单地图。

4. **训练方案**
   - WT 是否继续 4B、是否换更小模型/蒸馏；
   - 训练目标/损失/数据配比、门禁（JSON、幻觉、召回、unknown）；
   - MD 是否保持现有 BC/DAgger 方法（用户要求训练方法不随意改）；
   - 本地 8GB 显卡如何跑 4B 4bit / 是否需要蒸馏。

5. **Planner**
   - 一句话如何拆成 steps；
   - 失败/被打断如何重规划；
   - 如何统计 LLM 调用次数/token，证明比旧 `stardew_agent` 显著减少。

6. **测试与验收**
   - 给出具体测试用例：钓鱼、找 Penny（跨图/找不到）、矿洞→打怪→回家、节日、给猫取名；
   - 每个用例的验收标准；
   - 如何区分“程序动作跑通”和“语义链跑通”；
   - 如何记录 raw LLM JSON、归一化结果、失败原因，供后续训练。

7. **分阶段实施计划**
   - 按“先数据/契约，再训练，再 planner，再真机”排序；
   - 每阶段文件级改动、验收命令、风险。

## 5. 禁止的捷径（硬约束，违反任何一条方案直接作废）

- **禁止把 A* 当作语义目的地。** A* 只能做全局路径；判断“钓鱼去河边/找 Penny 去集市”必须由意图层完成，不能把目的地选择推给 A* 或坐标匹配。
- **禁止用 normalization 兜底。** normalization 只能用于记录/诊断 LLM 的原始输出，不能作为正式方案；必须用严格 JSON Schema/约束解码保证输出正确。
- **禁止把 52 个动作重新暴露给 LLM 逐步选择，但不是禁用它们。** 52 个动作全部保留为执行原语；到达目的地/交互点后，由本地语义层或 MD 调用 `fish / interact / use_tool / fight / ...`。被削减的是 LLM 调用次数和 schema，不是动作能力。
- **禁止表面补丁。** 方案必须解决语义层、数据层、训练层、执行层的根因，不允许把根因留到以后。
- **禁止用测试数据/造数据替代真实导出。** 水面、岸边、NPC 地点、节日地图必须从游戏真实对象导出。
- **禁止针对单存档、单 NPC、单地图写死。** 所有规则必须来自真实导出数据或可泛化模型。
- **禁止把 planner 做成固定脚本模板。** planner 必须由模型根据意图和真实状态生成步骤，失败时能重规划。
- **禁止只建议更大模型/更多算力作为唯一答案。** 可以讨论模型选型，但必须解释数据、schema、planner、验收；不能把问题归结为“换大模型”。
- **禁止用“A\* 兜底所以链路通了”作为验收。** 验收必须区分算法动作跑通与语义链跑通。

## 6. 其他约束

- 不要把 52 个动作重新塞回 LLM 逐步选；但方案必须保留 52 个动作作为执行层，并说明“到达后由谁调用、调用顺序、失败怎么回退”。
- 不要针对单个存档、单个 NPC、单个坐标写死。
- 不要改坏已修好的真实数据链路（读档、下床、切图、场景切换、地图导出）。
- 方案要能解释：为什么当前 WT 训练目标必须改；哪些数据必须补；哪些是 planner 职责而不是 WT 职责。
- 输出中文，结构化，直接可执行。
