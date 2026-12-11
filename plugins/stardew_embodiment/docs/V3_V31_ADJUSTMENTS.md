# WT v3.1 对评审意见的逐条调整

对应 `meowlisis_d224ed6_v31_training_handoff` 的 8 处硬伤与 6 条红线，已落地如下。

## 一、运行时（保留）

- 未回退任何 v3 清理：WT 单入口、只读校验、物理坐标锚定、P0/UI 顺序、真实失败升级均保留。
- `wt_server.py` 已删除；正式部署统一使用插件目录自带的 `tools/llama.cpp/llama-server.exe`（GGUF + LoRA）。

## 二、训练管线 8 处修复

| # | 问题 | 修复 |
|---|---|---|
| 1 | `enable_thinking=False` 漏传 | 新增 `render_no_think()`，Stage A/B、verify、predict 全部走同一模板；verify 里做 32 条 Top-16 命中率 ≥85% 硬断言 |
| 2 | KL 索引错位 + 默认 CE-only | `encode_record` 返回 `prefix_len/assistant_len`，collate 透传 `prefix_lens`；新增 `aligned_top16_kl` 按 `prefix_len-1` 逐样本切片；`run_v31_gpu.sh` 不再传 `--ce-only` |
| 3 | 9 原语 / 7 kind 覆盖为 0 | 新配额表覆盖 19 kind × 21 primitive，构建前 `assert_taxonomy_covered()`，manifest 任一原语 support=0 直接报错 |
| 4 | 缺 search 模式、从不注入 location_hint | 12% npc/pet 生成 `search_candidates_unknown_location`；30% 显式 `location_hint`（与 gold 目的地一致）、5% 不可达 hint → 升级样本 |
| 5 | 捷径学习（kind→primitive 1:1） | 同 kind 多原语：crop 4 种、mine 2 种、chest 2 种；意图按“子原语”生成，模型必须读 `intent_text`；25% 填真实 `relevant_objects` |
| 6 | 负样本/升级样本残缺 | 缺 4 类工具各 10%、满包 5%、低体力、shop/festival 强制升级、攻略任务归升级集；`money/energy/health/free_slots/is_festival` 改为随机真实值 |
| 7 | 关键词死表 + 情境/状态脱节 | 删除 `FAMILY_KEYWORDS`；改为“情境→required_weather/required_map”绑定，构建器按绑定选锚点/天气 |
| 8 | 切分泄露 + 门禁未调真校验 | `split_of` 改 `md5(scenario_id + intent前10字)` 分桶；test/val 对每个原语/模式补足最小样本；门禁调用 `WorldTranslatorV3Service._parse_wt_json + validate_output`，验收 21 原语 F1、search F1、升级 P/R、location_hint 服从率 |

## 三、Wiki 方案调整（评审裁决）

- **停止 5260 页全量抓取**（已触发 HTTP 567）；只用本地 1.6.15 `Data__*.json` + `wiki_core_titles.txt`（82 页核心）。
- 攻略式复杂任务（如镇长短裤）不再塞进 `npc_interact`，统一归 `escalate_to_main_llm` 升级样本。
- 模组/同人内容在语料清洗时过滤。

## 四、数据与门禁

- 目标 36,000 条：19 kind、21 primitive、4 mode、30% 显式 location_hint、5% 冲突升级、15–18% 升级集、25% 非空 relevant_objects。
- 门禁：真实 validate 通过率 ≥99.5%、JSON 100%、幻觉 0、12 族 F1、21 原语 F1≥0.88、search F1≥0.90、升级 P/R≥0.92、location_hint 服从≥98%。

## 五、第二轮复查追加修复

- 运行时：`_start_task` 对 `WTError` 与 `destination_resolution_mode=="escalate_to_main_llm"` 都显式升级并返回 `escalated`，不再落回 `_ground_and_execute`，`machine_collect` 不再绕过 WT。
- 数据：语料改为 `(kind,primitive)` 25 个独立文件；补 10% 缺工具采样；`relevant_objects` 去 `name`；`search_candidates` 与输入同 clock；`descend_mine` 补 Underground 采样；本地实体/对象快照保证包含锚点；`scenario_id` 改情境 md5；quests/festivals 归升级；接入 `wt_v3_facts.json`；Wiki 只认 82 个核心标题并清掉旧挂画缓存。
- 训练：门禁混淆按原语/动作族分别查；去掉提前 `.float()`；`load_teacher_cache` 校验 fingerprint；Stage A 每 2000 条分片落盘（partial 文件会被 verify 拒绝）。
- 部署：统一用 `tools/llama.cpp/llama-server.exe`；插件自动拉起时关闭 thinking，`wt_meta.constrained` 由服务端 JSON Schema 能力决定。

## 六、第三轮复查追加修复（分布与泄露）

- 删除 `local_snapshot` 的伪造锚点注入：只使用真实地图对象/实体；本图对象类样本改为从快照里选真实对象，NPC/宠物只从本图 12 个真实实体里选；跨图与 search 样本不再把外图坐标塞进当前图。
- 地图名：所有遍历改用 `_game_maps()`，过滤 `level_*` 虚拟文件名；`descend_mine` 由 `level_NNN_0` 映射为真实 `UndergroundMineN`；`in_mine` 只认 `UndergroundMine/MineShaft`，与运行时一致。
- 语料隔离：`SUBTASK_DESC_BY_KEY` 按 `(kind,primitive)` 定制描述；shop/festival/pet/animal 使用各自 tag 情境池；quests/festivals 不再混入 npc。
- 切分：`split_of` 同时检查当前图与目的地图的地图家族，哈希键只用 `scenario_id`（情境 md5），同情境变体不再被打散。
- 扩充窄情境池：tv/machine/forage/till/plant/use_tool/tidy 均扩到 10–13 条以上，减少 3 条情境硬撑 875 句的塌缩。
- 事实绑定：`wt_v3_facts.json` 改为只生成中文季节/天气情境，不再把英文鱼名灌进语料；`infer_weather` 能正确绑定 `required_weather`。
- 训练运维：Stage A 支持 `.partial.pt` 续跑；`run_v31_gpu.sh` 加 `--save-every 500`；`predict_wt_v3.py` 默认 `max_new_tokens=768`，与线上一致。

## 七、第四轮复查追加修复（分布正确性）

- 删除 `local_snapshot` 覆写：树/箱/电视/机器等不再被改成 `local_objects[0]` 的随机石头/杂草；目标坐标只来自 `world_index_brief` 的真实候选。
- `enter_mine`：`Mine` 从 `TEST_MAP_FAMILY` 移出（测试留出改为 `SkullCave/Caldera/Beach`），车站/入口样本不再全进 test；数据集统计与 `stage_verify` 改按 `gold.arrival_action.primitive_cmd` 计真实正样本。
- `search_candidates_unknown_location`：构造时移除目标实体、把 `entity_live_location` 置 None，与线上“暂未定位”一致；`animal` 目标坐标置 None，由执行器实时定位，不再编随机格。
- 情境池：`npc` 只取好感/日程/闲聊；shop/festival 用各自 ESC；`animal` 不再混入存箱子；facts 情境去重，不再 40 条重复怪物句。
- 跨图规则：对象坐标类 kind 全部 `cross=False`；主 LLM 规划提示词新增硬规则——跨图必须先输出“前往/回/走到 <地点>”的纯移动步，下一步再做交互，禁止合并。
- 训练日志：`loss` 改为按实际 micro-batch 数求平均，不再虚高 grad_accum 倍；`.partial.pt` 增加 `rows_hash`，数据变了会拒绝续跑。

## 八、capabilities 重构（决策权归 LLM，执行封装保留）

- 删除 `event_skip`、`sell_items`、`machine_collect`、`furniture_interact`（电视改走 WT `kind=tv`）；未知 capability 直接升级，不再落回 WT 猜。
- `upgrade_backpack` 不再自动点“购买/升级”：新增 `go_shop(shop)`，只走到柜台 `interact` 打开菜单即停，买卖由 `ctl_ui` 的主 LLM 决策；`buy_backpack()` 已删除。
- `affordances` 不再每轮把升级/买动物/出货塞进 `state`，只保留 `facility_batch`（当前图 Action 设施，开界面即停）；`build_opportunities` 返回空，停止广告式诱导。
- 保留 `upgrade_tool` / `upgrade_house` / `buy_animal` / `place_item` / `ship_all` / `festival_join` 后端，由主 LLM 显式 `goal_type=capability` 调用；系统提示词用紧凑列表说明，不再依赖 state 里的长 JSON。
- 规划提示词明确：去商店买种子/升级背包用 `go_shop`，不要用 `target_hint.kind=shop`（WT 只原地升级）。

## 九、第五轮复查修复（商店/跨图/切分）

- `shops.py` 按真实 1.6.15 Action 修正：`SeedShop` 默认 `Buy General`、`counter="backpack"` 才走 `BuyBackpack`；`FishShop=Buy Fish`、`Saloon=Saloon`、`Blacksmith/AnimalShop/Carpenter` 精确匹配，跳过 `Message/Letter/NPCMessage/Door/Warp/DropBox`；`counter` 统一小写，未知 counter 直接升级。
- `go_map` 拒绝 `level_*` 离线文件名；`controller` 删除已由 `ctl_tasks` 提前拦截的 `facility_batch` 死分支；`facility_batch` 不再先过 WT。
- `upgrades.py/economy.py` 改走 `executor._command()`，失败补 `needs_escalation + escalation_reason`；`exec_primitives` 删除“背包满私自倒箱子再重试”。
- 数据集跨图收敛：只给 `npc/pet/animal/home/mine/shipping_bin/water_shore/water_source` 开跨图（home/mine 65%），资源类 tree/rock/debris/forage/crop/explore 一律本图，跨图资源由主 LLM 先 `go_map`；船/水/发货箱跨图强制 `location_hint=dest_map`。
- `ensure_support` 重写：逐 key 补、整 `scenario_id` 组迁移、迁移前检查 train 原语不低于 100、用 id 集合重建列表；新增 train/val/test 每原语最小样本断言（全量 100/10/30）。
- `search_candidates_unknown_location` 补 `target_entity_id` 与 `primitive_args.target_name`；`animal` 不再参与 search。
- 情境串味过滤：harvest/water 排除播种翻地，explore 排除采集，store_items 排除任务/整理；tv/machine/till/plant/use_tool/tidy/shop/animal 情境均扩到 ≥20–30 条。

## 十、文件

- 生成：[gen_wt_v31_intents.py](D:\.Meowlisis\plugins\stardew_embodiment\scripts\tools\gen_wt_v31_intents.py)
- 构建：[build_wt_v31_dataset.py](D:\.Meowlisis\plugins\stardew_embodiment\scripts\tools\build_wt_v31_dataset.py)
- 训练：[train_wt_v3_distill.py](D:\.Meowlisis\plugins\stardew_embodiment\train\wt\cloud\train_wt_v3_distill.py)
- 预测/门禁：[predict_wt_v3.py](D:\.Meowlisis\plugins\stardew_embodiment\train\wt\cloud\predict_wt_v3.py)、[eval_wt_v31_gates.py](D:\.Meowlisis\plugins\stardew_embodiment\train\wt\common\eval_wt_v31_gates.py)
- 流水线：[run_v31_gpu.sh](D:\.Meowlisis\plugins\stardew_embodiment\train\wt\cloud\run_v31_gpu.sh)
