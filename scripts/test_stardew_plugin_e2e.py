# -*- coding: utf-8 -*-
"""星露谷数字人 v2：不依赖真游戏的契约自检（可离线跑）。

覆盖：
1. 插件能被主程序 PluginLoader 加载，SDK 契约成立；
2. 真实世界索引（87 地图 / 岸边 / NPC 日程 / 跨图图 / 作物 / 采集物 / 营业时间）可读；
3. 真实网格 + 11 通道 + A* 正确；
4. WT v2 四态接地在真实索引上给出四态与合法 JSON（严格校验必须通过）；
5. MD v3 数据集（若已生成）通道/维度/门禁字段完整；
6. WT v2 数据集 manifest 与 6 族配比合理；
7. 门禁脚本 self-test 通过。
"""
from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = ROOT / "plugins" / "stardew_embodiment"
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(PLUGIN_DIR))

RESULTS = []


def check(name: str, cond: bool, detail: str = "") -> bool:
    RESULTS.append((name, bool(cond), detail))
    print(f"[{'PASS' if cond else 'FAIL'}] {name}" + (f"（{detail}）" if detail else ""))
    return bool(cond)


def main() -> int:
    ok = True

    # 1) 插件加载
    from func.toolbox.plugins.loader import PluginLoader  # noqa: E402
    plugin = PluginLoader(str(ROOT / "plugins")).load("stardew_embodiment")
    ok &= check("插件可被主程序加载", plugin is not None and getattr(plugin, "id", "") == "stardew_embodiment")
    ok &= check("SDK 契约成立", hasattr(plugin, "trigger_tools") and hasattr(plugin, "interface_tools")
                and hasattr(plugin, "prompt_hint") and hasattr(plugin, "qq_knowledge"))
    ok &= check("未游玩时 prompt_hint 不泄露进度", "矿洞" not in plugin.prompt_hint())
    tools = plugin.trigger_tools()
    ok &= check("控制工具已注册", len(tools) == 1 and tools[0].name == "stardew_embodiment_control")

    # 2) 真实世界索引
    from agent.world_data import WorldData  # noqa: E402
    from agent.grid_world import build_grid  # noqa: E402
    from agent.schemas_v2 import MacroPlanStep, TargetHint  # noqa: E402
    from agent.world_translator_v2 import GroundedWorldIndex, WorldTranslatorV2Service  # noqa: E402

    world = WorldData().load()
    ok &= check("真实地图索引", len(world.locations) >= 80, f"{len(world.locations)} 地点")
    ok &= check("真实可钓岸边", len(world.fishing) >= 10 and sum(len(v) for v in world.fishing.values()) > 100,
                f"{len(world.fishing)} 张图 / {sum(len(v) for v in world.fishing.values())} 个岸边格")
    ok &= check("NPC 实时索引", len(world.npcs) >= 30, f"{len(world.npcs)} NPC")
    ok &= check("宠物索引", len(world.pets) >= 1, str([p.get("name") for p in world.pets]))
    ok &= check("跨图图连通", world.hops("FarmHouse", "Town") < 99, f"FarmHouse->Town {world.hops('FarmHouse', 'Town')} 跳")
    ok &= check("真实门含营业时间", world.shop_hours("SeedShop") is not None, str(world.shop_hours("SeedShop")))
    ok &= check("作物/采集物真实数据", len(world.crops("Farm")) > 0 and len(world.forage("Forest")) > 0,
                f"Farm 作物 {len(world.crops('Farm'))} / Forest 采集物 {len(world.forage('Forest'))}")
    ok &= check("真实传送点", len(world.portal_tiles("Farm")) >= 5, f"Farm {len(world.portal_tiles('Farm'))} 个连接点")

    # 3) 真实网格 + 11 通道 + A*
    grid = build_grid(world.map_payload("Farm"), "Farm")
    ok &= check("真实网格尺寸", grid is not None and (grid.width, grid.height) == (80, 65),
                f"{grid.width}x{grid.height}" if grid else "None")
    path = grid.astar((64, 15), (39, 48))
    ok &= check("真实地图 A* 可规划", bool(path) and len(path) > 20, f"{len(path) if path else 0} 步")
    ch = grid.build_11ch(intended_portals=[(10, 12)])
    ok &= check("11 通道整图", ch.shape == (11, 65, 80), str(ch.shape))
    win = grid.window(ch, 64, 15)
    ok &= check("21×21 自我中心窗口", win.shape == (11, 21, 21) and win[4, 10, 10] == 0.0, str(win.shape))

    # 4) WT v2 四态
    svc = WorldTranslatorV2Service(GroundedWorldIndex(world))
    cases = [
        ("去找到小猫并摸摸它", "pet", "味噌", "FarmHouse", 1200),
        ("去找 Penny 聊聊天", "npc", "Penny", "FarmHouse", 1200),
        ("去河边钓鱼", "water_shore", None, "Farm", 900),
        ("去矿洞挖矿", "mine", None, "Mountain", 900),
        ("去种子店买种子", "shop", None, "Town", 1200),
        ("去摘点野果", "forage", None, "FarmHouse", 1200),
        ("回家睡觉", "home", None, "Town", 2300),
        ("去参加节日", "festival", None, "Town", 1200),
        ("去见一个不存在的人", "npc", "不存在的村民", "Town", 1200),
    ]
    modes = set()
    for intent, kind, name, cur, clock in cases:
        step = MacroPlanStep(step_id="chk", intent_text=intent, goal_type="location_activity",
                             target_hint=TargetHint(kind=kind, name=name))
        out, rep = svc.ground_step(step, cur, (2, 2), "sun", clock, ["竹鱼竿", "斧头"], [], [],
                                   {"has_rod": True, "money": 500})
        modes.add(out.destination_resolution_mode)
        ok &= check(f"WT 四态合法：{intent}", rep.valid and out.schema_version == 2,
                    f"{out.destination_resolution_mode}/{out.destination.map_name}")
    ok &= check("四态均有覆盖", len(modes) == 4, str(sorted(modes)))

    # 5) MD v3 数据集（可选）
    md_dir = PLUGIN_DIR / "datasets" / "movedecision_v3"
    if md_dir.is_dir() and (md_dir / "manifest.json").is_file():
        import numpy as np  # noqa: E402
        man = json.loads((md_dir / "manifest.json").read_text(encoding="utf-8"))
        shards = sorted(md_dir.glob("*.npz"))
        ok &= check("MD v3 分片存在", len(shards) >= 1, f"{len(shards)} shards")
        if shards:
            arr = np.load(shards[0])
            ok &= check("MD v3 通道/窗口", tuple(arr["obs"].shape[1:]) == (11, 21, 21), str(arr["obs"].shape))
            ok &= check("MD v3 flags 维度", tuple(arr["flags"].shape[1:]) == (8,), str(arr["flags"].shape))
            ok &= check("MD v3 场景覆盖 7", len(man.get("scenarios", {})) >= 7, str(sorted(man.get("scenarios", {}))))
    else:
        print("[SKIP] MD v3 数据集还没生成（先跑 collect_movedecision_v3.py）")

    # 6) WT v2 数据集
    wt_dir = PLUGIN_DIR / "datasets" / "wt_v2_sft"
    man_path = wt_dir / "manifest.json"
    if man_path.is_file():
        man = json.loads(man_path.read_text(encoding="utf-8"))
        ok &= check("WT v2 数据集规模", man.get("total", 0) >= 20000, str(man.get("total")))
        counts = man.get("family_counts", {}).get("train", {})
        total = sum(counts.values()) or 1
        ratios = {k: v / total for k, v in counts.items()}
        ok &= check("6 大样本族齐备", len(ratios) == 6, str(sorted(ratios)))
        ok &= check("配比接近计划", abs(ratios.get("cross_map_grounding", 0) - 0.25) < 0.06
                    and abs(ratios.get("unknown_location_search", 0) - 0.20) < 0.06,
                    {k: round(v, 3) for k, v in ratios.items()})
        ok &= check("真实来源记录", man.get("real_sources", {}).get("maps", 0) >= 80,
                    str(man.get("real_sources")))
    else:
        print("[SKIP] WT v2 数据集还没生成（先跑 build_wt_v2_dataset.py）")

    # 7) 门禁脚本自检
    gates = PLUGIN_DIR / "train" / "eval_wt_v2_gates.py"
    if gates.is_file():
        proc = subprocess.run([sys.executable, str(gates), "--self-test"], capture_output=True, text=True,
                              encoding="utf-8", errors="replace")
        ok &= check("门禁脚本 self-test", proc.returncode == 0, (proc.stdout or proc.stderr or "")[-160:])
    else:
        print("[SKIP] eval_wt_v2_gates.py 不存在")

    print("\n结果:", "全部通过" if ok else "有失败项")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
