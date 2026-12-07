# scripts/tools

从 `tools/` 移出的数据/训练辅助脚本。`tools/` 现在只保留 llama.cpp 运行时及其强相关
（`llama.cpp/`、`fetch_llamacpp.py`、`download_gguf.py`、`wt_server.py`、`ssh_forward.py`）。

| 脚本 | 作用 |
|---|---|
| `export_real_world.py` | 从游戏 REST 导出 87 个地点、逐格地图、资产 |
| `export_mines.py` | 导出 150 层真实矿洞 |
| `export_world_v2.py` | 导出岸边/NPC/宠物/特殊地图/跨图图 |
| `crawl_game_data.py` | 全量导出游戏 Content（地图+123 张 Data 表） |
| `build_wt_v2_dataset.py` | 构建 WT v2 QLoRA 数据集（6 族/双留出） |
| `validate_real_world.py` | 校验导出数据与数据集 |
| `merge_movedecision_v3.py` | 合并 MD v3 分片 |

用法示例：

```powershell
runtime\311\python.exe scripts\tools\export_real_world.py
runtime\311\python.exe scripts\tools\build_wt_v2_dataset.py --total 24000
```

这些脚本默认从 `__file__` 往上两级定位插件根目录，移动后已同步更新。
