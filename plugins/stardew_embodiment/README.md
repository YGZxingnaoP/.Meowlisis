# Stardew Embodiment Plugin & Dual-Model Training Pipeline

面向 `YGZxingnaoP/.Meowlisis` 的星露谷数字人后端插件与双模型训练工程，严格实现 **LLM + WorldTranslator (1B SFT) + MoveDecision (A* + 2D BC/PPO) + SMAPI 无视觉事件接口** 四层架构。

## 目录结构（可直接整包放入 `.Meowlisis/plugins/stardew_embodiment/`）

- `plugin.py` & `__init__.py`：**插件根目录入口**（严格匹配 `YGZxingnaoP/.Meowlisis/plugins/<plugin_id>/plugin.py` 加载规范，实现 `ToolboxPlugin`）
- `agent/`：事件驱动星露谷后端核心包（4 级中断路由 + 乐观锁 `plan_epoch` + 静态 KV 前缀缓存 + Action Masking + Circuit Breaker + 独立 4 类记忆与 LLM 自主日记）
- `train/`：双模型独立采集与训练管线
  - `sim_env_2d.py` + `collect_movedecision_data.py` + `train_movedecision.py`（50/50 绕路-破障平衡地图 + 势能差分奖励 + CoordConv + DAgger + ONNX 导出）
  - `collect_worldtranslator_data.py` + `train_worldtranslator_sft.py`（20% 困难负样本 + QLoRA 微调 + 上线 4 项硬门禁评测）
  - `self_test_browser.py`（零 GPU 的 5 项核心不变量自检）
- `smapi_ref/EventPushServer.cs`：SMAPI C# 本地 WebSocket 事件推送接口（主线程 `ConcurrentQueue` + 300ms 防抖）
- `INTEGRATION_AND_AUDIT_GUIDE.md`：Meowlisis 对接指南与深度架构优化手册

## 快速运行

```bash
pip install -r requirements.txt

# 1. 运行 5 项核心不变量自检
python train/self_test_browser.py

# 2. 采集 MoveDecision 2D 轨迹并训练 BC + DAgger + 导出 ONNX
python train/collect_movedecision_data.py --episodes-per-scenario 200
python train/train_movedecision.py --epochs 12 --dagger-rounds 2

# 3. 构造 WorldTranslator 1B SFT 数据集（含 20% 困难负样本）、微调并跑 4 项硬门禁评测
python train/collect_worldtranslator_data.py --count 20000
python train/train_worldtranslator_sft.py --base-model Qwen/Qwen3-1.7B
python train/train_worldtranslator_sft.py --eval-only --data datasets/worldtranslator_sft.jsonl
```
