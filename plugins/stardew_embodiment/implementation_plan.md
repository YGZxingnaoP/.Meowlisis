# 星露谷数字人 v2：双层语义规划、6GB 显存本地模型与分层移动重构计划（修订版）

将星露谷数字人从「规则物体筛选 + 单步裸调 LLM + 超过 6 格即卡死的 2D 移动」重构为真正的**双层语义规划与执行闭环**：主 LLM 负责宏大计划、带明确行动指向的小计划输出、人格记忆与复杂界面交互；6GB 显存友好的本地 WorldTranslator v2 负责小计划拆解、去向明确与**去向不明（如“去找到小猫摸摸”）**的四态语义接地、跨图目标与简单原语编排；MoveDecision v3 保持 BC/DAgger 训练并引入**局部前瞻路标、地图连接点（Warp/Door/Ladder）显式通道与三层反直线简单样本稀释机制**，同时将完整方案文档、新版 C#/Python 插件代码、数据采集与训练/验收脚手架同步更新至工作台并支持一键导出。

---

## 用户确认与修订要点

> [!IMPORTANT]
> 本修订版完整保留既有四项核心架构方向，并针对你的最新反馈重点深化了三项关键设计：

- **双层 Planner 与复杂交互边界**：主 LLM 将长期意图拆成 2–5 个带清晰指向的小计划（允许地点留空由本地层解析），遇到复杂交互（对话选择、商店买卖、给宠物取名、战斗吃药撤退、节日抉择）时仍由主 LLM 直接调用交互工具决策；本地 WT v2 负责小计划接地、简单交互原语编排与感知摘要压缩。
- **6GB 显存平衡模型选型**：推理主力采用 **Qwen3-1.7B + GBNF/Guided JSON 约束解码**（Q4_K_M 约 1.5GB 显存，6GB 显卡可与星露谷稳定同跑），已下载的 **Qwen3-4B-Instruct-2507** 作为离线/云端 Teacher 负责口语多样化改写与困难样本蒸馏，高配机可无缝切回 4B。
- **【修订新增】主 LLM 明确行动指向 + WT v2 去向不明动态实体理解**：主 LLM 必须输出含明确行动对象与类型线索的 `MacroPlanStep`（例如不说含糊的“摸小猫”，而是输出“去找到小猫并摸摸它”，允许 `location_hint: "unknown"`）；WT v2 通过四态解析机制，把去向不明的宠物/NPC/探索任务自动落成「当前图直接追踪 / 跨图已知追踪 / 有序候选地点巡检转追踪 / 缺前提升级主 LLM」。
- **【修订新增】WT v2 数据集准备细化**：明确 6 大真实样本族的原始 Mod 资产组装公式、精确字段样例、Teacher 改写 + 物理真值 100% 校验闭环、防坐标背诵（ID 盐化/随机站位/多时段组合）与位置/意图双留出门禁。
- **【修订新增】MD v3 地图连接点建模 + 反直线样本稀释**：网格升级为 **11 通道**（显式区分「本次要穿过的目标连接点」与「沿途禁止误踩的无关 Warp/门」），并引入「轨迹迂回比分层采样 + 步级关键帧挖掘/直线步下采样 + DAgger 失败簇聚焦回放」三层反稀释机制，防止简单直线步淹没复杂绕障、窄门穿行与动态追人梯度。

---

## 1. 核心理念与目标概览

- **解决的核心痛点**：
  1. 现有 WorldTranslator 仅做“8 个固定标签筛 16 个近处物体”，无法理解“去钓鱼”“去找到小猫摸摸”“去找 Penny 聊天”等自然语言意图，更无法处理去向不明的实体搜索与候选回退；
  2. 现有主 LLM 输出缺少硬 Schema 与结构化去向线索，既容易乱写 `move_task` 依赖 normalization 补丁，也未与本地层建立“简单交互本地闭环、复杂交互升级主 LLM”的清晰契约；
  3. 现有 MoveDecision 在真实农场超过 6 格即 `blocked`（21×21 窗口感受野不足、缺少方向/路标输入），且未对地图连接点（Warp/Door/Ladder）建模（容易误踩切图或找不到门），更缺少对大量无脑直线步的去稀释机制；
  4. 现有真实数据缺少可钓鱼岸边、NPC 实时位置与日程、宠物实时归属图、节日 Temp 地图与危险矿洞变体，且旧测试绕过了 WT→MD 语义链。
- **核心收益**：保留全部 52 个 Mod 动作原语不缩水，将主 LLM 工具面压缩为高层宏规划 + 复杂交互工具；本地 1.7B 模型在 6GB 显存内稳定完成意图接地与简单交互编排；MD v3 在长距复杂地形与跨图连接点衔接中真正自主上岗，大幅降低单日主 LLM Token 消耗并可量化验收。

---

## 2. 用户体验与工作台视觉设计

工作台延续既有专业暗色开发者控制台语言，遵循高密度 SaaS 控制台与抗 AI 廉价感规范进行升级：

- **关键交互流**：
  1. **双层语义链与工作流视图**：内置 6 大真实端到端场景（含新增「去找到小猫摸摸（去向不明→查实时/巡检→追踪抚摸）」以及「去钓鱼」「跨图找 Penny / 找不到回退集市」「矿洞打怪回家睡觉」「节日参与」「给小猫取名」），动态展示 `主 LLM MacroPlanStep → WT v2 四态解析与接地 → 跨图连接点接力 + MD v3 11 通道前瞻运动 → 简单动作闭环或复杂界面升级主 LLM` 全过程，并同步对比「程序动作跑通」与「语义链跑通」指标及 Token 账本。
  2. **双模型训练与反稀释配置视图**：展示 WT v2 6 大样本族精确配比与 6GB 显存选型矩阵；展示 MD v3 11 通道说明（含目标连接点 vs 禁止误踩 Warp）、三层反直线稀释比例调节器，以及按距离档位（≤6 / 7–20 / 21–50 格）与连接点穿行成功率的分项门禁。
  3. **Meowlisis 主链路与计划队列视图**：在 `prompt_hint()` 实时预览中联动展示当前宏计划队列进度与挂起复杂交互状态，保持日常闲聊非侵入静默过滤与里程碑主动分享冷却。
  4. **后端代码沙盒与文档导出视图**：直接查阅详细重构与训练方案手册及全部新版 Python/C# 模块，在浏览器 Pyodide 中一键执行 v2 Schema 严格校验、去向不明四态解析测试、MD v3 连接点掩码与直线稀释单元测试，并打包 `.zip` 一键导出。
- **视觉识别与主题体系**：
  - *美学方向*：克制、高密度的暗色工程控制台，单层扁平容器搭配 1px 细描边，杜绝卡片嵌套、粗左边框、静态胶囊标签与装饰性圆点。
  - *色彩体系（60-30-10）*：冷深板岩画布 `#0B0F17`（60%），结构面板 `#111827` / `#161E2E` 与细描边 `#232D3F`（30%），10% 强调预算按语义分工——正常/导出 `#10B981`、语义接地与目标连接点 `#38BDF8`、复杂升级/防误踩警示 `#F59E0B`、硬校验拦截 `#EF4444`（均配显式中文标签）。
  - *字体与布局*：`Plus Jakarta Sans` 界面正文配合 `JetBrains Mono` + `tabular-nums` 等宽指标，元数据纯文本加 `·` / `/` 分隔；1440px 桌面基准（左侧 248px 导航 + 顶部三段式栏 + 单主 CTA），反馈延迟 ≤150ms。

---

## 3. 核心架构与模型训练深度设计

### 决策一：主 LLM 显式指向契约 + WT v2「四态去向解析」（含去向不明追踪）
- **主 LLM 输出规范（为什么要求“去找到小猫摸摸”而不是“摸小猫”）**：
  - 主 LLM 在生成 `MacroPlanStep` 时，必须遵循「**动词 + 目标对象 + 行动意图线索**」规范，通过严格 JSON Schema 输出：
    - `intent_text`：清晰表达找寻与目标行为（如「去找到小猫并摸摸它」「去海边或河边钓鱼 5 次」「去找 Penny 聊聊天」）；
    - `goal_type`：`location_activity | entity_interaction | area_exploration | return_and_rest`；
    - `target_hint`：`{ kind: "pet" | "npc" | "animal" | "water_shore" | "mine" | "shop" | "crop" | "forage", name: "小猫" | "Penny" | null, location_hint: "unknown" | "Beach" | ... }`。
  - **关键原则**：主 LLM 不必知道小猫或 Penny 此刻的具体坐标或在哪张图，允许诚实填 `location_hint: "unknown"`，但必须明确表达“要去找这个实体并干什么”，严禁输出没有对象的空泛词（如“随便逛逛做点事”）或私自编造坐标。
- **WT v2 四态去向解析（`destination_resolution_mode`）**：
  - 当 WT v2 收到主 LLM 的 `MacroPlanStep`（哪怕 `location_hint: "unknown"`）+ 真实世界索引后，必须明确落入以下 4 种解析态之一：
    1. `exact_local_entity`（当前图直接命中）：小猫/NPC 就在当前地图实时实体清单里 → 直接输出 `move_strategy: "track_entity"` + 真实 `entity_id` + 到达后简单原语（如 `interact` 摸小猫）；
    2. `cross_map_known_entity`（跨图实时命中）：Mod 只读全局查询返回小猫今天雨天在 `FarmHouse`（或 Penny 此刻在 `Town`）→ 输出 `destination.map_name = "FarmHouse"` + 跨图目标连接点 → 跨图到达后自动转入 `track_entity` 追踪并交互；
    3. `search_candidates_unknown_location`（**去向不明的动态搜索闭环**）：当前图未见且无确定实时坐标（如小猫跑去未知区域、NPC 日程切换中或玩家只说“去摘点野果”）→ WT v2 依据真实世界索引与实体习性/日程，输出按概率排序的 `search_candidates[]`（例如找宠物：`[Farm 庭院区, FarmHouse 室内]`；找 Penny：`[Town 图书馆, Town 集市广场, Trailer]`；钓鱼：`[Beach 码头岸边, Forest 河岸]`），执行器按序跨图并在进图后自动扫描实体，一旦发现立即切换 `track_entity` 追上去完成简单交互；
    4. `escalate_to_main_llm`（复杂界面或前提缺失）：到达后触发对话选项、商店界面、给猫取名、战斗危险，或全部候选地点巡检完毕仍找不到 / 缺少必备工具（如没鱼竿）→ 立即挂起本地循环并把浓缩感知与原因回报主 LLM 决策。

### 决策二：WT v2 数据集准备的精确规范（6 大真实样本族 + 防背诵 + 6GB 蒸馏）
- **原始真实资产来源（全部由 C# Mod 只读接口真实导出，零手工编造）**：
  1. `locations/*.json`（87+ 真实 GameLocation 的尺寸、碰撞、物件、地形、建筑与全部 `warps`/`doors`）；
  2. `fishing_spots.json`（调用游戏原生 `isWaterTile` + `Pathfinder.IsPassable` + `BestCast` 导出的真实可抛竿站立格、朝向与水域质量簇）；
  3. `npc_and_pet_index.json`（调用游戏真实 `Utility.getAllCharacters` 与当季当天 `NPC.Schedule` 导出的 NPC/宠物实时归属图、各时段日程地点与候选常驻区）；
  4. `special_maps.json`（120 层普通矿洞 + 30 层骷髅洞穴 + 危险矿洞变体 + 节日 Temp 地图真实快照）；
  5. `world_graph.json`（全部跨图连通边与精确门/Warp 入口坐标）。
- **每条训练样本的精确组装方式**：
  - **System Prompt**（固定极简规则）：定义 WT v2 四项职责（语义接地 / 四态去向解析 / 简单原语编排 / 感知摘要）与硬约束（只选输入中真实存在的地点/区域/ID，`target_accessibility` 恒为 `"unknown"`）。
  - **User Input**（紧凑 JSON，控制 ≤900 tokens 以保证 1.7B 低延迟）：
    - `macro_step`（含 `intent_text`, `goal_type`, `target_hint`）；
    - `player_context`（当前地图、站位、时间、天气、体力、持有工具摘要，如是否有鱼竿/斧头/镐子）；
    - `world_index_brief`（按需检索的紧凑真实候选：可达地点与跨图跳数、真实可钓鱼岸边簇摘要、目标 NPC/宠物的实时位置或真实日程候选表、节日状态）；
    - `local_snapshot`（当前地图距玩家最近且带真实 ID 的物体与动态实体，以及当前地图关键出口列表）。
  - **Assistant Output**（严格 JSON，作为唯一计算 Loss 的段落）：
    - 完整输出 `WTOutputV2`（含 `destination_resolution_mode`、`semantic_intent`、`destination`、`move_strategy`、`arrival_action`、`relevant_objects`、`dynamic_entities_summary`、`environment_summary`、`needs_escalation`）。
- **6 大样本族精确配比（建议总规模 24,000–32,000 条）**：
  1. **跨图地点/岸边功能区接地（25%）**：钓鱼（河边/海滩/湖边岸边格选择）、下矿入口、出货箱/商店、农场浇水收菜等；覆盖有工具正常执行与缺工具上报升级；
  2. **去向明确实体追踪（20%）**：NPC/宠物/动物在当前图（直接 `track_entity`）或在已知另一张图（先 `cross_map_travel` 再 `track_entity`）；
  3. **去向不明搜索与回退候选（20%）**：专门覆盖“去找到小猫摸摸”“去找 Penny 聊天”“去看看附近有没有野生采集物”等 `location_hint: "unknown"` 且实体不在当前图或暂未定位的场景，训练模型正确生成有序 `search_candidates[]` 与找不到后的自然引导语；
  4. **简单交互原语编排与环境感知压缩（15%）**：到达后的 `fish / harvest / water_crops / interact / use_tool / pickup / sleep` 序列编排，同时把真正重要异常（如快没体力、作物枯萎、门口有怪物）写入感知摘要回传主 LLM；
  5. **复杂交互识别与主 LLM 升级（10%）**：识别需要主 LLM 接管的场景（对话选项、买什么种子、给小猫取名、节日抉择、遭遇强怪），输出 `execution_owner: "escalate_main_llm"` 而绝不擅自乱点；
  6. **困难负样本与抗幻觉对抗（10%）**：输入中故意缺失目标实体/商店打烊/鱼竿不在背包/夹杂干扰无关实体，强迫模型走 `search_candidates` 或 `escalate`，严禁编造 ID、坐标或臆测可达性。
- **防过拟合与 Teacher 蒸馏工艺**：
  - **多源随机组合**：每张地图随机采多个玩家站位、随机叠加季节/天气/时段、对物体 ID 进行格式不变的坐标/实体多样性采样，避免背诵单一存档快照；
  - **Qwen3-4B Teacher 表达扩增**：用已下载的 `Qwen3-4B-Instruct-2507` 对程序从真实世界构造出的结构化真值样本，将 `intent_text`（用户/主 LLM 口语化指令）和 `reason` 改写成 15+ 种自然中文变体（如“去撸一下猫”“帮我找下小猫顺便摸摸头”“去水边甩几杆”），再经过**100% 确定性程序校验器**验明所有地点名/ID/坐标/动作名零漂移后，才写入 `Qwen3-1.7B` 训练集；
  - **严格双留出切分**：按**整张地图家族留出**（例如 `Forest` 留验证、`Mine` 与 `Beach` 子簇留测试）+ **未见自然语言句式模板留出**，彻底杜绝训练集自评假象。

### 决策三：MD v3 地图连接点（Warp/Door/Ladder）显式建模 + 三层反直线稀释
- **为什么必须专门设计连接点与反稀释？**
  - 星露谷是强多图切图游戏：一张图上同时存在多个 Warp/门（例如农舍门口、巴士站出口、煤矿森林出口、鸡舍门）。模型必须同时具备两种能力：**当目标是某连接点时精准踩入，当目标不是连接点时绝不顺路误踩切图**。
  - 同时，真实大地图（如 `Farm`、`Town`、`Forest`）上随机两点间的 A* 路径中，75%–85% 的单步都是毫无悬念的“开阔地直线前进”，若原样喂给 BC/DAgger，模型梯度会被直线步严重稀释，遇到 U 形栅栏、窄门拐角、绕开无关 Warp 或动态追人时立刻卡死或反复横跳。
- **MD v3 11 通道 21×21 输入与多尺度网络设计（仍保持 BC + DAgger + <1MB ONNX）**：
  - **11 通道自我中心局部张量**：
    - `Ch0` 可通行地形、`Ch1` 不可破坏墙体/水域、`Ch2` 可交互物体、`Ch3` 可破坏障碍（按 `break_cost` 归一化）、`Ch4` 当前玩家位置、`Ch5` 最终目标（若在窗内）、`Ch6` 动态实体（NPC/宠物/怪物）、`Ch7` **局部前瞻路标热力（5–7 格 Lookahead Waypoint，根治 >6 格失明）**、`Ch8` **目标连接点掩码（`intended_portal_mask`：本次需要进入的门/Warp/矿洞梯子）**、`Ch9` **非目标连接点危险区（`hazard_portal_mask`：沿途严禁误踩的其他 Warp/TouchAction）**、`Ch10` **近期访问足迹衰减热图（`visit_heatmap`，彻底消灭往复震荡死循环）**。
  - **8 维 `policy_flags`**：`[allow_destroy, max_break_cost_norm, is_tracking_entity, is_entering_portal, waypoint_dx, waypoint_dy, goal_dx, goal_dy]`。
  - **网络结构**：保留轻量 CoordConv + Player-Cell Gather 框架，在残差骨干中加入 **多尺度空洞卷积分支（dilation = 1, 2, 4）**，让有效感受野完整覆盖 21×21 窗口并精准感知门框与远端障碍，导出 ONNX 仍 <1MB、CPU 推理 <2ms；推理侧叠加硬 Action Masking（非目标 Warp 格硬掩码禁止踏入、未授权禁止 `BREAK`）。
- **新增连接点专项训练场景（扩展至 7 大场景）**：
  - 在原有 `static_path / dynamic_obstacle / entity_tracking / authorized_break / map_recovery` 基础上，新增：
    - `portal_approach_and_enter`（精准穿过真实地图的门/Warp/矿洞梯子，且中途绕过其他无关连接点）；
    - `portal_avoidance_transit`（在密集出入口/建筑门前穿行或追逐路过门口的宠物/NPC，严禁误踩非目标 Warp 切图）。
- **三层反直线简单样本稀释机制**：
  1. **轨迹级困难度分层采样（Hardness-Stratified Sampling）**：按路径迂回比 `detour_ratio = astar_len / manhattan`、门框/连接点紧邻度、障碍密度与是否动态变向/破障，强制控制训练局配比为 **Easy（直线开阔）15% : Medium（常规绕障）35% : Hard（U 形死胡同 / 窄门连接点 / 破障权衡 / 动态追人）50%**；
  2. **步级关键帧挖掘与直线步下采样（Critical-Step Mining）**：遍历每条专家轨迹，自动标记每一帧是否为「关键决策步」（转向点、3×3 邻域有障碍或非目标连接点、`BREAK/INTERACT` 动作、动态目标位移帧、或 DAgger 分歧帧）。**连续无障碍直线步按 75% 概率下采样剔除（保留的仅给 `0.25x` 损失权重），关键决策步 100% 保留并赋予 `2.5x` 损失权重**，并在数据清单中显式统计 `straight_ratio_before → straight_ratio_after`；
  3. **DAgger 失败簇聚焦回放（Failure-Cluster Replay）**：每轮 DAgger 只将偏离专家、往复震荡、误触非目标连接点或卡死点前后 ±6 步的局部片段重点加入训练集，避免大段无脑直线再次稀释模型权重。

---

## 4. 技术架构与数据策略

### 双层规划、四态去向解析与连接点协同架构图

```
┌──────────────────────────────────────────────────────────────────────────────┐
│                     Meowlisis 主链路 (对话 / 记忆 / 主动分享)                  │
│   prompt_hint(宏计划队列 + 当前活动 + 心情)  ◄──►  UserIntent / 复杂交互回呼    │
└───────────────────────────────────────┬──────────────────────────────────────┘
                                        │ (宏规划 / 复杂界面时唤醒)
                                        ▼
┌──────────────────────────────────────────────────────────────────────────────┐
│  Layer 1 · 主 LLM (云端 Qwen3.7-flash · 严格 JSON Schema)                     │
│  • 输出带明确行动指向的 MacroPlanStep (含 intent_text / goal_type / target_hint│
│    例如「去找到小猫并摸摸它」, 允许 location_hint="unknown" 绝不编坐标)         │
│  • 复杂交互决策: 对话选项 / 商店买卖 / 给猫取名 / 战斗吃药撤退 / 节日抉择        │
│  • 自主第一人称日记 & 长期情绪记忆                                             │
└───────────────────────────────────────┬──────────────────────────────────────┘
                                        │ 1 条激活的 MacroPlanStep
                                        ▼
┌──────────────────────────────────────────────────────────────────────────────┐
│  Layer 2 · 本地 WorldTranslator v2 (Qwen3-1.7B + GBNF 约束解码 · ~1.5GB VRAM) │
│  输入: MacroPlanStep + 真实世界紧凑索引 (87图/岸边/NPC与宠物实时及日程/当前图)   │
│  输出: WTOutputV2 (四态去向解析，零 normalization 放行)                        │
│  ┌──────────────────┬───────────────────────┬──────────────────────────────┐ │
│  │ exact_local /    │ search_candidates     │ arrival_action & escalation  │ │
│  │ cross_map_known  │ (去向不明有序巡检表)    │ 简单原语本地执行/复杂交主LLM │ │
│  └────────┬─────────┴───────────┬───────────┴──────────────┬───────────────┘ │
└───────────┼─────────────────────┼──────────────────────────┼─────────────────┘
            │ 目标地图 + 跨图连接点链 + 单图局部前瞻路标 (5–7格)│ 到达后简单原语
            ▼                                                ▼
┌───────────────────────────────────────────┐  ┌───────────────────────────────┐
│ Layer 3 · MoveDecision v3 (BC+DAgger ONNX)│  │ Layer 4 · 本地执行器与状态机    │
│ • 11通道 21×21 (路标+目标连接点+禁踩Warp+  │  │ • 保留全部 52 个 Mod 原语调用   │
│   足迹热图) + 8维 policy_flags             │  │ • 去向不明按候选图逐图扫描命中  │
│ • 多尺度空洞残差网 + 三层反直线稀释训练     │  │   即切换 track_entity 追踪交互  │
│ • 硬 Action Masking (0违规破障/0误踩切图)  │  │ • 遇复杂界面/P0 立即升级主 LLM  │
└───────────────────┬───────────────────────┘  └──────────────┬────────────────┘
                    │ 逐帧移动 / 追踪 / 精准穿门 / 授权破障      │ 执行原语 & 读状态
                    ▼                                         ▼
┌──────────────────────────────────────────────────────────────────────────────┐
│  Layer 5 · SMAPI Mod (Meowlisis.StardewEmbodiment · REST 8766 + 事件队列)     │
│  • 真实世界导出: 地图/Warps/真实岸边/NPC与宠物实时位置及日程/节日Temp/危险矿洞  │
│  • 完整事件回推: DayStarted/DayEnding/ActionResult/MenuOpened/Combat/Vitals  │
│  • 动作后强制刷新当前图状态，消除脏物体残留与 dead handler                      │
└──────────────────────────────────────────────────────────────────────────────┘
```

### 核心数据契约摘要

- **主 LLM 输出 `MacroPlanResponse`**：`mode ("macro_plan" | "complex_ui_action" | "wait")`、`thought`、`mood`、`plan_steps[]`（每步强制含 `step_id`, `intent_text`, `goal_type`, `target_hint: { kind, name, location_hint }`, `stop_condition`）、`complex_action`（仅复杂界面态填写）。
- **WT v2 输出 `WTOutputV2`**：保留 v1 全部字段并新增 `schema_version: 2`、`destination_resolution_mode`（四态枚举）、`semantic_intent`、`destination`（含 `map_name`, `area_type`, `target_tile`, `entry_portal_id`, `search_candidates[]`）、`move_strategy`（`move_to_tile | move_to_area | track_entity | cross_map_then_track | cross_map_then_act`）、`arrival_action`（`execution_owner: "local_primitive" | "escalate_main_llm"`, `primitive_cmd`, `primitive_args`, `repeat_budget`）与 `needs_escalation`。
- **MD v3 任务 `MoveDecisionTaskV2`**：显式携带 `target_portal`（若本段以穿门/踩 Warp 结束）、`avoid_portals[]`（本图禁止误踩的其他连接点坐标集）、`lookahead_radius: 6`、`fallback_candidates[]` 与 `on_arrival_primitive`。

### 6 大端到端语义链验收用例（严禁程序动作绕过充数）

每条用例均记录原始 LLM JSON、Schema 严格校验结果、WT v2 接地模式、MD v3 自主步数占比、非目标 Warp 误踩次数（必须为 0）、A* 兜底触发率与真实 Token 消耗：

1. **去找到小猫摸摸（去向不明 → 动态追踪）**：主 LLM 输出「去找到小猫并摸摸它」（`location_hint: "unknown"`）→ WT v2 若当前图有小猫则直出 `exact_local_entity + track_entity`，若不在当前图则通过 Mod 实时查询/候选巡检（`Farm` / `FarmHouse`）跨图穿门进入 → MD v3 绕障且不误踩其他 Warp 追上移动中的小猫 → 本地执行抚摸原语完成。
2. **一句话去钓鱼**：主 LLM 下发「去河边或海边钓鱼」→ WT v2 从真实岸边导出选中 `Beach` 或 `Forest` 合法站立格与抛竿朝向 → 跨图连接点接力 + MD v3 走至岸边 → 本地调用 `fish` 原语完成指定次数。
3. **跨图找 Penny & 找不到回退**：当前图无 Penny → WT v2 结合实时查询与真实日程输出目的地及有序 `search_candidates`（如集市/图书馆）→ 跨图穿门后启动 `track_entity`；若首站落空自动切下一候选并引导「去集市找找」，全部落空才回呼主 LLM。
4. **矿洞 → 下层 → 打怪 → 回家睡觉**：主 LLM 一次输出多步宏计划 → WT v2 接地至矿洞入口/梯子连接点，遇怪/低血触发 P0 升级主 LLM 决定战斗或吃奶酪撤退，临近宵禁推进回家睡觉并由主 LLM 写第一人称日记。
5. **节日参与**：基于真实节日状态与 Temp 地图导出进入节日现场，遇到节日对话/活动选项时升级由主 LLM 决策。
6. **给小猫取名**：触发真实 `NamingMenu` 时本地层立刻挂起并交给主 LLM 结合人格取名，存入长期记忆。

### 交互式工作台组件与状态映射

- **四层工作流与语义链视图**：支持切换上述 6 大端到端用例，展示主 LLM `MacroPlanStep`、WT v2 四态解析 JSON、MD v3 11 通道（高亮目标连接点与禁止误踩 Warp + 前瞻路标）2D 动态回放以及 Token 账本对照。
- **双模型训练与门禁视图**：展示 WT v2 6 大样本族配比与 6GB 显存/4B Teacher 蒸馏配置；展示 MD v3 7 大场景、三层反直线稀释比例（含稀释前后直线占比统计）及分距离档位/连接点安全率门禁。
- **Meowlisis 主链路视图**：实时同步宏计划队列进度、去向不明搜索状态与复杂交互挂起状态到 `prompt_hint()` 预览，保留非侵入话题过滤与主动分享门控。
- **后端源码与沙盒视图**：内置完整重构方案手册（含面向 `D:\.Meowlisis\plugins\stardew_embodiment` 的分阶段文件级改动与验收命令）及全部新版 Python/C# 脚本，支持 Pyodide 浏览器内一键运行自测与 `.zip` 打包导出。
