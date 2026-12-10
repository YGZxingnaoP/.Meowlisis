# 开发者参考：开销与工具覆盖对比

> 这是开发/选型参考，不是使用说明。面向使用者的介绍见插件 [README](../README.md)。

## 一、和「每一步都问主 LLM」的方案比

对照项目：[dsh-stardew-blind-whale-farmer](https://github.com/Darianliu23/dsh-stardew-blind-whale-farmer)
（SMAPI Mod + MCP + DSH 插件，主 LLM 每一步读取文字状态并 tool calling）。

按对方 README 的估算：每步 10k–14k 输入 token、10–20 秒一步，约 **1–2M 输入 token/小时**。

本插件最近一次实机日志（`logs/events.jsonl`，冬 14–16，125.6 分钟）：

| 指标 | 实测 |
|---|---|
| 主 LLM 请求 | 59 次（约 28 次/小时） |
| 真实输入 / 输出 token | 192,656 / 16,910 |
| 折算输入 token | ≈ 92,000/小时 |
| WT 本地调用 | 22 次（无 API 费用） |
| MD 本地推理 | 每段走路（无 API 费用） |

云端 API 开销约为对方的 **1/11–1/22**，且动作不需要等 API 往返；代价是本地要跑
Qwen3-1.7B（Q8_0 约 1.75 GB）+ 133 MB LoRA + 0.38 MB MD ONNX。

## 二、工具覆盖差在哪

对方 README 自述 72 个工具；本插件是 59 个 Mod 动作 + 3 个通用能力（`go_map` / `go_shop` / `ship_all`）
+ 10 个 `mp_*`（部分与动作同义）。数量差约 **10–15 个（~20%）**，差的是后期内容与便利工具。

| 类别 | 本插件 | 差距 |
|---|---|---|
| 核心日常 | 移动、工具、农活、钓鱼、动物、商店、送礼、收集包、节日、睡觉、界面、合成、存储/出货 | 基本齐平 |
| 姜岛/后期内容 | 无专用工具：核桃、鹦鹉、美人鱼、修船、野外办事处、精通、爷爷评分、完美度、怪物图鉴、Joja、特别订单/齐先生、奖券机 | 缺 10+；可用 `interact` / `menu_click` / `go_map` 硬做，但不稳 |
| 便利与交互 | 缺 `use_item`、`read_mail`、`list_chests`、`trash_item`、`reserve_items`、`cancel_action`、`forage`、`furniture`、`use_bomb`、`pan`、建筑移动 | 缺 10 左右；存储/出货/丢弃可组合现有动作 |
| 火山/战斗 | `explore_mine` 只下普通矿洞；无炸弹/远程/走位 | 战斗反应更强，内容工具更少 |
| 联机 | `mp_*` 全套、多小屋、聊天分级、借床、集合 | 更细 |

结论：日常自主生活 + 联机不受影响；“全内容自动化 / 姜岛 100%”差距明显，但缺口多是独立
`services` 能力，补起来不需要动 WT/MD 模型。
