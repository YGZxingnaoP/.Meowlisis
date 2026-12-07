# v3 真机验收记录

日期：2026-12-07（游戏内 Spring 1–2，测试存档 `Test_453649310`）
运行时：WT = llama-server Qwen3-1.7B-Q8_0 + wt_v2_lora_r3（8089）；MD = movedecision_v3 ONNX；Mod DLL 当前源码构建。

| 能力 | 证据 |
|---|---|
| NPC 对话 | 皮埃尔：`interact` → `Dialogue`，正文“我今晚要用烛光晚餐和星露红酒，给卡洛琳一个惊喜”；结果 `needs_escalation=True`（交给主 LLM 处理对话），不再假完成 |
| 商店 | SeedShop 从 `(6,19)`→`(4,19)` 靠近柜台，`interact (4,18)` 打开 `ShopMenu`；背包腾空后 `buy 防风草种子 ×30` 成功，花费 600g |
| 农场 5x6 | `FarmTask` 先 `_travel("Farm")`；`clear 64,18→68,23`、`till 30/30`、`plant_seeds` 种下 30 格防风草；`/state.meta.farm.crops=30` |
| 钓鱼 | WT `water_shore` → `_repair_fish_tile` 找真实岸点 `(39,48)`，MD 走过去；`fish` 抛 4 格，钓 5 次（湿透的报纸/浮木），体力 198 |
| 矿洞 | `MineTask` 进入 `UndergroundMine1`；此前同一实现敲石、下梯、背包满撤退均通过 |
| 睡觉 | `_execute_home("回家睡觉")` → 走回 FarmHouse → `sleep`，成功到次日 06:00 |
| 用户目标 | “农场 5x6 种下，种子不够先买”强制生成 `farm_shop → farm_plant`；sticky 目标跨“离开矿洞/回地面”前置步保留，升级时优先传 sticky |
| WT 锚定 | `location_hint=Forest` 强制目的地 `Forest`，不再落 Backwoods/Desert |
| ForceClearUI | 单测：强关前写入 `last_ui`（正文/选项）与 memory `ui_force_clear`，再 `force_clear_ui`；下一次规划可读 |
| 模块化 | `agent` 46 模块，最大 `grounding/wt_service.py` 473 行；旧路径薄 shim 全部可导入 |
| 回归 | `test_refactor_fast.py` 24/24；`test_stardew_plugin_e2e.py` 全部通过 |

## 关键修复

1. WT 对 NPC 只给 `escalate_main_llm` + `none`，主 LLM 反复“聊几句”却永远不 `interact`；改为 `interact + npc:名字`，目的地按“当前图真实看到 > 相近时段日程 > 过期 live”选。
2. FarmTask 曾在 Town 按 Farm 坐标清地；增加“非 Farm 先 `_travel("Farm")`，到不了就停”。
3. Mod `GoAdjacentAuto` 把子移动的 `ActionResult.Success` 透传，动作执行器提前结束，工具没挥出去；改为过滤子移动成功结果后再继续工具动作。
4. SeedShop 柜台可站格是 `(4,19)`；从 `(4,16)` 的柜台口袋无法移动，已改用外侧接近。
5. `ShopMenu.tryToPurchaseItem` 在背包满/部分菜单状态下不成交；增加真实价格、真实背包空间的补购买，并在购买前用 `ship_items` 腾格。
6. 钓鱼 WT 只给“水边”没给站位时，先用游戏 `fishing_spots` 找真实岸点，MD 走过去再 `fish`，避免 Mod 内部寻路。
7. `ForceClearUI` 同时恢复 `CanMove`/清 `controller`，避免“无菜单但 can_move=false”。
8. `wt_service.py` 超 500 行，锚定逻辑拆到 `grounding/wt_anchor.py`。

## 已知限制

- 潘妮在 Trailer 内屋，需要 2 心好感才能进门；测试用皮埃尔验证 NPC 对话。
- 商店购买依赖先腾背包；这是游戏规则，不是失败。
- 冬季无作物种子；验收把测试存档切到春季（`Spring 1`），未改游戏代码。
