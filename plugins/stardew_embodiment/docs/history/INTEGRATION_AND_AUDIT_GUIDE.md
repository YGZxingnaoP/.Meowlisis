# 星露谷数字人插件：代码体检、Meowlisis 对接指南与深度架构优化手册

> **历史文档（已被取代）**：当前真实执行层是 `game_mod/` 的 REST 8766，
> 不是本文件描述的 WebSocket 8769。最新方案见
> [PLAN_星露谷数字人_真实对接_2026-12-05.md](../../工作流程解析/docs/PLAN_星露谷数字人_真实对接_2026-12-05.md)。

> 适用对象：`YGZxingnaoP/.Meowlisis` 新星露谷插件（`agent/` + `train/` + `smapi_ref/`）  
> 核心架构：**主 LLM（语义决策 & 自主日记） + WorldTranslator（~1B SFT） + MoveDecision（A* + 2D BC/PPO） + SMAPI 无视觉事件推送**

---

## 一、代码自查与已全部落地的工程优化清单

在对首版导出的 Python / C# 工程逐行体检并完成二轮改造后，所有高优先级缺陷与优化均已**直接落入导出的源码中**：

1. **修正插件目录结构：`plugin.py` 与 `__init__.py` 已移至插件根目录**
   - *原问题*：首版将 `plugin.py` 放在了 `agent/plugin.py`，不符合 `YGZxingnaoP/.Meowlisis/plugins/<plugin_id>/plugin.py` 的自动加载规范。
   - *已落地*：根目录直接提供 `plugin.py` 与 `__init__.py`，内部使用 `from .agent.*` 挂载子模块，支持将整包直接解压到 `.Meowlisis/plugins/stardew_embodiment/` 即插即用。
2. **修复 `MoveDecision2DPolicyNet` 空间方向信息丢失 + 接入 DAgger + 硬动作掩码**
   - *已落地*：`train/train_movedecision.py` 已实现 **CoordConv 坐标通道 + Player-Cell Gather + 类别平衡权重 + `run_dagger_rounds()`（DAgger 纠偏微调）**；推理端 `agent/move_decision_service.py` 已实现 `compute_action_mask()` 硬动作掩码（0 撞永久墙、0 未授权破障）与连续失败熔断（Circuit Breaker, 60s 软障碍 TTL）。
3. **破障 vs 绕路平衡：50/50 双模式地图 + 势能差分奖励（防 Reward Hacking）**
   - *已落地*：`train/sim_env_2d.py` 的 `authorized_break` 场景已改为 **50% 封死必破（`must_break`）+ 50% 短绕路缺口（`prefer_detour`）**，奖励函数全面升级为基于 `_shortest_opt_cost()` 的 **势能差分 `ΔΦ - stamina_cost`**，并区分 `task_mode`（`clear_path_to_move` vs `collect_resource`）。
4. **想法与操作异步协调：4 级中断路由 + `plan_epoch` 乐观锁 + 静态 KV 前缀 + 长期记忆完结态**
   - *已落地*：`agent/agent_controller.py` 已实现 **P0（紧急硬打断 + `cancel_move` + `interrupted_task`）/ P1（UserIntent）/ P2（任务完成 + `plan_epoch` 校验）/ P3（静默本地重规划）** 四级路由、双阶段快照进度刷新、以及面向 Prompt Prefix Caching 的静态系统前缀分离；`agent/memory_manager.py` 已为长期记忆补齐 `id / status(active|resolved|expired)` 闭环方法。
5. **WorldTranslator 质量门禁：20% 困难负样本 + `guided_json` 约束解码 + 4 项自动门禁脚本**
   - *已落地*：`train/collect_worldtranslator_data.py` 注入 20% 困难负样本与畸形噪音样本；`agent/world_translator_service.py` 附带 `WORLD_TRANSLATOR_JSON_SCHEMA` 支持 vLLM/llama.cpp 约束解码；`train/train_worldtranslator_sft.py` 内置 `evaluate_worldtranslator_gates()`（支持 `--eval-only` 一键验收）。
6. **SMAPI C# 主线程安全与防抖**
   - *已落地*：`smapi_ref/EventPushServer.cs` 已补齐 `ConcurrentQueue<string>` 主线程消费队列与 300ms 跨格事件防抖。

---

## 二、如何对接 `.Meowlisis` 与星露谷 SMAPI（实操步骤）

### 2.1 对接 `YGZxingnaoP/.Meowlisis` 主链路（插件放置与隔离）

1. **放置目录（即插即用）**：将导出的完整工程目录（或其中的 `plugin.py`、`__init__.py` 与 `agent/` 目录）直接放入 `.Meowlisis/plugins/stardew_embodiment/`，确保目录结构为：
   ```text
   .Meowlisis/plugins/stardew_embodiment/
   ├── __init__.py
   ├── plugin.py           # 根目录入口：导出 Plugin(ToolboxPlugin) 与 PLUGIN
   └── agent/              # 事件驱动核心子包（零轮询、独立记忆、双模型服务）
   ```
   与原有旧版 `plugins/stardew_agent/` 保持不同插件 `id`，可在配置中关闭旧插件、启用 `stardew_embodiment`，完全互不干扰。
2. **验证三处接口挂载**（已在根目录 `plugin.py` 中对齐 `ToolboxPlugin`）：
   - `trigger_tools()`：仅暴露轻量控制工具 `stardew_embodiment_control(action=start|stop|suggest, suggestion=...)`。
   - `prompt_hint()`：每次主链路对话时，直接从内存 `O(1)` 读取 `LiveContextSnapshot.render_prompt_hint()`（约 80–120 tokens），**零轮询、零阻塞**。用户问“你在干嘛 / 心情咋样 / 昨天发生啥了”，主链路无需调用任何游戏工具就能自然作答。
   - `qq_knowledge()`：QQ 渠道复用同一份内存只读块，确保多端人设与当前游戏状态一致。
3. **存储严格隔离**：`PluginMemoryManager` 默认读写独立目录 `data/stardew_embodiment/`（`memory.json` 与 `diaries.json`），绝不写入 `.Meowlisis` 主链路记忆库，避免游戏琐事污染日常伴侣记忆。
4. **接入主 LLM 回调与双模型路径**：在根目录 `plugin.py` 的 `Plugin.setup(ctx)` 中，将 `.Meowlisis` 现有的文本模型调用封装（如 `textgen.chat`）注入 `llm_chat_fn`，并配置本地模型路径：
   ```python
   # 在根目录 plugin.py 的 setup(self, ctx) 中注入主模型与本地小模型地址
   def llm_chat_fn(messages):
       return ctx.llm_chat(messages)  # 替换为 Meowlisis 内部统一文本调用函数

   self.controller.llm_chat_fn = llm_chat_fn
   # 可在 Meowlisis 插件配置中填入：
   # world_translator_url = "http://127.0.0.1:8001/v1/chat/completions"
   # movedecision_onnx_path = "checkpoints/movedecision/movedecision_2d.onnx"
   ```

### 2.2 对接 SMAPI 游戏侧（无视觉事件推送）

1. 在星露谷 SMAPI C# Mod 项目中引入 `smapi_ref/EventPushServer.cs` 的事件推送与主线程命令队列模式，监听本地 `ws://127.0.0.1:8769/ws/`。
2. **只推语义增量，禁止每帧全图推送**：
   - 切换地图（`Player.Warped`）时推一次完整多通道地图快照（`MapChanged`）。
   - 平时仅在 `ObjectListChanged`、NPC/怪物跨 Tile（`(int)tileX / (int)tileY` 改变）、血量/体力跨阈值（如跌破 30% / 15%）或 `MoveDecision` 单任务完成时推送增量 JSON。
3. 在 `agent/game_bridge.py` 启动 `asyncio` 事件分发循环（`connect_smapi_ws()` + `dispatch_loop()`），挂在后台独立事件线程中运行，不阻塞 Meowlisis 主线程。

### 2.3 对接两个本地小模型（WorldTranslator & MoveDecision）

- **WorldTranslator (~1B SFT)**：使用 `train/train_worldtranslator_sft.py` 微调合并 LoRA 后，用本地 `vLLM` 或 `llama.cpp server` 起在 `http://127.0.0.1:8001/v1/chat/completions`，在 `WorldTranslatorService(endpoint_url=...)` 填入地址即可。所有输出强制经过 6 项程序硬校验，任何幻觉实体都会被拦截并安全回退。
- **MoveDecision (2D)**：使用 `train/train_movedecision.py` 导出 `checkpoints/movedecision/movedecision_2d.onnx`，传入 `MoveDecisionService(onnx_model_path=...)` 由 ONNX Runtime CPU 毫秒级推理，配合确定性 A* 兜底。

---

## 三、深度架构诊断：5 大核心难点与工程优化方案

### 难点 1：寻路中「绕路 vs 破障开路」的平衡（核心难题）

你敏锐地指出了这个问题——如果权重设计不好，模型要么**死活不破障（绕大远路甚至卡死）**，要么**见石就砸（变成拆迁队，浪费体力且破坏玩家农场布局）**。

**建议采用「三层决策平衡公式」：**

1. **权限硬边界（主 LLM 决定能不能破）**：
   - 永远由主 LLM 根据场景语义设置 `path_policy.allow_destroy_obstacles` 和 `max_break_cost`。例如：农场里种植区周围设为 `false`（绝不乱砸），矿洞探索/赶路追怪时设为 `true`（允许砸碎普通矿石，但 `max_break_cost=3` 不去死磕高消耗大岩石）。
2. **经济等价成本模型（A* 与模拟环境统一口径）**：
   - 把破坏障碍折算成**等价绕路步数** `C_eq`：
     `C_eq = base_swing_steps + stamina_weight * break_cost + tool_switch_penalty`
   - 例如：砸一块 `break_cost=2` 的矿石，如果 `C_eq = 6` 步，那么：
     - 绕路只需多走 3 步 → **必然选择绕路**（省体力、不破坏地形）；
     - 绕路需多走 12 步或通道被封死 → **选择破障开路**。
   - **关键训练细节**：模拟环境中的随机地图必须同时包含“近距离可绕路（应绕行）”和“长绕路/封死通道（应破障）”两类样本，各占约 50%，不能让 `authorized_break` 场景里每次都必须破障，否则模型会学成“只要授权就一定乱砸”！
3. **防 Reward Hacking 的势能差分奖励（RL 阶段必改）**：
   - **严禁**给“破坏障碍”固定正奖励（如 `+2.0`），否则 PPO 会专门找石头砸来刷分。
   - 改为：**破障本身扣除体力负奖励 `-0.4 * break_cost`**，同时按每一步对真实最短路距离 `d_opt(s)` 的缩短量给予势能奖励 `Φ(s') - Φ(s)`：只有当砸掉这块障碍让 `d_opt` 骤降（比如原本绕路 18 步变成直走 4 步，净赚 `+14 * 0.25 - 0.8 = +2.7`）时，总奖励才是正的！
4. **严格分离两种任务标签**：
   - `collect_resource`（为了砍树/挖矿拿材料）走主 LLM 明确指定的目标对象交互；`clear_path_to_move`（为了借道）仅在 `MoveDecision` 路径上发生，二者在数据采集时分字段标注，绝不混淆。

---

### 难点 2：「想法（主 LLM）」与「操作（MoveDecision / 游戏执行）」的异步协调

沙盒游戏是实时流动的：主 LLM 思考可能耗时 1.5–4 秒，期间怪物会扑过来、村民会走远、玩家也可能突然在 QQ/主链路发消息说“别下矿了”。如果协调不好，会出现**精神分裂**（嘴上说回家，脚还在往矿洞走）或**死锁**。

**建议落地以下 3 个工程机制：**

1. **`plan_epoch` 乐观锁 + 中断分级（Interrupt Priority）**：
   - 每次主 LLM 生成新语义决策，`plan_epoch += 1`；旧 `epoch` 返回的延迟事件直接丢弃。
   - 定义 4 级中断：
     - **P0（紧急硬打断，立即取消当前 MoveTask 并唤醒主 LLM）**：血量 < 25%、体力 < 10%、时间 ≥ 23:30 防晕倒、怪物贴脸攻击。
     - **P1（软中断，当前原子步结束后唤醒主 LLM）**：用户在 Meowlisis 主链路提出新建议（`UserIntent`）。
     - **P2（任务结束唤醒主 LLM）**：`MoveDecision` 返回 `completed` 或 `failed(unreachable/target_missing)`。
     - **P3（静默本地消化，不唤醒主 LLM）**：追踪的 NPC 走动 1~2 格、路上出现小障碍可局部绕开——全部由 `MoveDecision` 内部增量重规划完成。
2. **双阶段快照提交（消除“说和做脱节”）**：
   - 主 LLM 刚拍板时立即写入 `LiveContextSnapshot.current_goal / current_thought / current_mood`；
   - `MoveDecision` 执行过程中只轻量刷新 `current_activity`（如“正绕过花坛追潘妮，距离还剩 4 格”），绝不覆盖主 LLM 的想法与心情。这样玩家随时问“你在干嘛”，数字人永远言行合一。
3. **主 LLM 的“执行中状态感知”**：
   - 当主 LLM 被 P0/P1 提前打断唤醒时，把“被中断前刚做到哪一步（`interrupted_task` + 已走步数 + 剩余距离）”一起交给主 LLM，让它能像真人一样决定“就差两步了干完再走”还是“算了赶紧吃奶酪撤退”。

---

### 难点 3：双模型训练质量保障（决定最终能不能在真机跑稳）

#### A. `MoveDecision` 2D 模型的质量提升路线
1. **解决模仿学习（BC）的分布偏移（Covariate Shift）**：
   - 纯 BC 模型在训练集中只见过 A* 的完美轨迹，一旦真机推理走偏 1 格撞墙，就会进入没见过的状态然后原地鬼畜。
   - **必做优化：DAgger（Dataset Aggregation）**——每训完一轮 BC，让当前 2D 模型自己跑 500 局模拟环境，收集它走偏/卡住的状态，用 A* 专家在那些状态上重新标注正确动作并混入训练集，2~3 轮后撞墙鬼畜率通常可下降 80% 以上。
2. **动作类别不均衡处理**：
   - 真实轨迹里 85% 都是上下左右移动，`BREAK_OBSTACLE` 和 `INTERACT` 占比极低；训练时应对稀缺动作加 **Focal Loss / 类别权重（Class Weights）**，否则模型在终点前不敢按交互或不敢破障。
3. **Sim-to-Real 真实碰撞校准**：
   - 正式上星露谷真机测试时，记录所有「`MapManager` 认为可通行，但游戏实际移动被挡住」的坐标差值日志，定期回灌到模拟环境的碰撞规则和噪声扰动中。
4. **混合架构原则（工程保底）**：
   - 牢记你文档里的第 10 条铁律：**静态确定性寻路优先用 A* / D* Lite**；把 2D 神经网络重点用在“动态障碍实时反应、动态实体拦截追踪、复杂局部避障”上，并在模型输出非法移动（撞永久墙）时用 **Action Masking（合法动作掩码）** 在推理层硬过滤，直接保证 0 撞墙！

#### B. `WorldTranslator` (~1B SFT) 模型的质量提升路线
1. **上线前必须卡死 4 条评测门禁**（在独立测试集上跑自动脚本，不达标不接真机）：
   - JSON 严格可解析率 ≥ **99.5%**（推理侧强烈建议开启 Grammar / Structured Output 约束解码，如 llama.cpp GBNF 或 vLLM `guided_json`，直接把语法错误降到 0%）。
   - 实体 ID / 坐标幻觉率 = **0%**（叠加 6 项程序硬校验兜底）。
   - 目标高相关对象召回率（Recall@TopK）≥ **95%**（漏掉关键目标比多给两个无关物体危害大得多）。
   - `target_accessibility == "unknown"` 遵守率 = **100%**。
2. **SFT 数据集千万别只喂“干净正样本”**：
   - 在 6 类数据中保留至少 **15%–20% 困难负样本**：例如地图里没有任何符合当前目标的物体（应诚实输出 `relevant_objects: []`，绝不硬凑幻觉）、同名多物体（10 棵树里有 2 棵成熟 8 棵树苗）、物体刚被摧毁的残缺状态。
3. **0.5B vs 1.5B/1.7B vs 3B 选型建议**：
   - 结合你仓库 `.Meowlisis` 里已有 `Qwen3-1.7B` 验证路线，优先拿 **Qwen3-1.7B**（或 Qwen2.5-1.5B-Instruct）做主力实验，配合 QLoRA / LoRA + 4bit 量化本地部署，单次推理在消费级显卡上可压到 80–200ms。

---

### 难点 4：还有哪些高性价比的工程优化？

1. **主 LLM 静态前缀缓存（Prompt Prefix Caching）**：
   - 把不变的「人格设定 + 游戏规则 + 长期记忆摘要」严格放在 System Prompt 前半段，把每次变化的 `WorldTranslator JSON` 和近期 3 步反馈放在 User Prompt 最末尾；主流 API（DeepSeek / OpenAI / Anthropic）与本地 vLLM 都能自动命中前缀缓存，实际账单再降 **50%–70%**。
2. **SMAPI 侧语义聚合（防止事件风暴）**：
   - 怪物或 NPC 移动时每帧坐标都在变，C# Mod 侧按 **Tile 整数格变化 + 300ms 最小间隔（Debounce）** 推送 `EntityMoved`，避免 Python 侧被无意义亚像素事件淹没。
3. **长期记忆的「事件完结闭环」（防止死循环记仇）**：
   - 在 `PluginMemoryManager` 中给动机类长期记忆增加状态字段 `status: active | resolved | expired`。例如：当击杀矿洞第 5 层绿史莱姆后，主 LLM 写日记时同步把“找绿史莱姆复仇”标记为 `resolved`，并转化为新记忆“已经在第 5 层把场子找回来了，下次可以冲击第 10 层”——角色才真正有成长感！
4. **MoveDecision 连续失败熔断（Circuit Breaker）**：
   - 若同一目标连续 2 次因碰撞/卡点返回 `blocked`，自动在 `MapManager` 中把该异常格临时标为软障碍（TTL 60 秒）并连同失败原因上报主 LLM，避免主 LLM 反复下发同一个注定失败的移动任务烧 Token。

---

## 四、推荐的四阶段落地节奏（不贪大、每步可验证）

| 阶段 | 核心目标 | 验收标准（过关再进下一阶段） |
| :--- | :--- | :--- |
| **Phase 1：SMAPI 数据与 A* 闭环** | 跑通 C# 事件推送 + `MapManager` 多通道不覆盖 + A* 静态/授权破障移动 | 在真实农场和矿洞跑通 20 次移动与破障指令，0 跨线程崩溃、0 未授权破坏 |
| **Phase 2：双模型数据与离线评测** | 跑 `collect_movedecision_data.py` + DAgger 训出 2D 模型；跑 `collect_worldtranslator_data.py` 训出 1B LoRA | MoveDecision 5 场景成功率 ≥ 92% 且违规破障 = 0；WorldTranslator 测试集幻觉 = 0、召回 ≥ 95% |
| **Phase 3：主 LLM 语义闭环与日记** | 接入主 LLM、4 类独立记忆、中断优先级与睡前 LLM 自主日记 | 连续自主游玩 3 个星露谷游戏日，出现跨天记忆驱动行为（如复仇/补买种子）且日均成本可控 |
| **Phase 4：Meowlisis 主链路联调** | 启用 `ToolboxPlugin` 的 `prompt_hint()` / `qq_knowledge()` 与 `UserIntent` | 游玩途中随时问“你在干嘛/心情如何”能零轮询秒回真实想法与心情，提建议能自然改变后续行程 |
