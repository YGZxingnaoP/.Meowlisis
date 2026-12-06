# -*- coding: utf-8 -*-
"""v2 端到端语义链验收：主 LLM 计划 -> WT v2 四态接地 -> 真实执行器 -> 52 原语。

严格区分两个指标：
- `program_action_pass`：真实动作有没有跑成功（直接调 Mod 也算）；
- `semantic_chain_pass`：是否真的走了 主计划 -> WT v2 接地 -> 执行器 这条语义链。

`--dry-run` 只跑接地（不碰游戏），用于离线回归；默认连真实游戏跑。

用法：
    python train/eval_e2e_semantic_chain.py --dry-run
    python train/eval_e2e_semantic_chain.py --base http://127.0.0.1:8766 --out outputs/e2e_report.json
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from agent.executor_v2 import StardewExecutorV2  # noqa: E402
from agent.rest_client import StardewRestClient, StardewRestError  # noqa: E402
from agent.schemas_v2 import MacroPlanStep, TargetHint  # noqa: E402
from agent.world_data import WorldData  # noqa: E402
from agent.world_translator_v2 import GroundedWorldIndex, WorldTranslatorV2Service  # noqa: E402


@dataclass
class Case:
    id: str
    title: str
    steps: List[MacroPlanStep]
    expect_modes: List[str]
    note: str = ""


def _step(sid: str, intent: str, kind: str, name: Optional[str] = None,
          goal_type: str = "location_activity", location_hint: str = "unknown") -> MacroPlanStep:
    return MacroPlanStep(step_id=sid, intent_text=intent, goal_type=goal_type,
                         target_hint=TargetHint(kind=kind, name=name, location_hint=location_hint))


def build_cases(pet_name: Optional[str]) -> List[Case]:
    pet = pet_name or "小猫"
    return [
        Case(
            id="case1_pet_unknown",
            title="去找到小猫摸摸（去向不明 → 动态追踪）",
            steps=[_step("c1", f"去找到{pet}并摸摸它", "pet", pet, "entity_interaction")],
            expect_modes=["exact_local_entity", "cross_map_known_entity", "search_candidates_unknown_location"],
        ),
        Case(
            id="case2_fish",
            title="一句话去钓鱼",
            steps=[_step("c2", "去河边或海边钓鱼 5 次", "water_shore", None)],
            expect_modes=["exact_local_entity", "cross_map_known_entity"],
        ),
        Case(
            id="case3_npc_cross",
            title="跨图找 Penny 聊天（找到后交主 LLM）",
            steps=[_step("c3", "去找 Penny 聊聊天", "npc", "Penny", "entity_interaction")],
            expect_modes=["exact_local_entity", "cross_map_known_entity", "search_candidates_unknown_location", "escalate_to_main_llm"],
        ),
        Case(
            id="case4_mine_then_sleep",
            title="下矿 → 回家睡觉",
            steps=[
                _step("c4a", "去矿洞挖点矿石", "mine", None),
                _step("c4b", "回家睡觉", "home", None, "return_and_rest"),
            ],
            expect_modes=["exact_local_entity", "cross_map_known_entity", "escalate_to_main_llm"],
        ),
        Case(
            id="case5_festival",
            title="节日参与（非节日应诚实升级）",
            steps=[_step("c5", "去参加今天的节日", "festival", None)],
            expect_modes=["escalate_to_main_llm", "cross_map_known_entity"],
            note="真实节日状态为 false 时必须是 escalate，不许编造节日现场",
        ),
        Case(
            id="case6_naming_ui",
            title="给小猫取名（NamingMenu 交主 LLM）",
            steps=[_step("c6", "给小猫取个名字", "pet", pet, "entity_interaction")],
            expect_modes=["escalate_to_main_llm", "exact_local_entity", "cross_map_known_entity"],
            note="命名菜单绝不由本地层乱填",
        ),
    ]


def run_case(service: WorldTranslatorV2Service, executor: Optional[StardewExecutorV2],
             rest: Optional[StardewRestClient], case: Case, dry_run: bool) -> Dict[str, Any]:
    record: Dict[str, Any] = {"id": case.id, "title": case.title, "note": case.note, "steps": []}
    chain_ok = True
    program_ok = True
    for step in case.steps:
        cur_map, pos, weather, clock, tools, objs, ents, extra = "", (0, 0), "sun", 700, [], [], [], {}
        if not dry_run and rest is not None:
            try:
                meta = (rest.state().get("meta") or {})
            except StardewRestError as exc:
                record["error"] = f"游戏未连接：{exc}"
                return record
            player = meta.get("player") or {}
            game = meta.get("game") or {}
            cur_map = str(player.get("location") or "")
            pos = (int(player.get("tile_x") or 0), int(player.get("tile_y") or 0))
            weather = "rain" if game.get("raining") else ("snow" if game.get("snowing") else "sun")
            clock = int(game.get("time") or 700)
            tools = [str(i.get("name") or "") for i in (meta.get("inventory") or []) if i.get("name")]
            extra = {
                "has_rod": player.get("has_rod"),
                "money": player.get("money"),
                "energy": player.get("energy"),
                "health": player.get("health"),
                "max_health": player.get("max_health"),
                "free_slots": max(0, int(player.get("inventory_slots") or 36) - int(player.get("used_slots") or 0)),
                "is_festival": game.get("festival"),
                "menu": (meta.get("menu") or {}).get("type") or "",
            }
        else:
            cur_map = "FarmHouse"
            pos = (9, 9)
            tools = ["竹鱼竿", "斧头", "十字镐"]
            extra = {"has_rod": True, "money": 950, "energy": 220, "health": 100,
                     "max_health": 100, "free_slots": 8, "is_festival": False, "menu": ""}
        out, report = service.ground_step(step, cur_map, pos, weather, clock, tools, objs, ents, extra)
        step_rec: Dict[str, Any] = {
            "step_id": step.step_id,
            "intent": step.intent_text,
            "wt_mode": out.destination_resolution_mode,
            "wt_destination": out.destination.map_name,
            "wt_map": out.destination.area_type,
            "primitive": out.arrival_action.primitive_cmd,
            "owner": out.arrival_action.execution_owner,
            "wt_valid": report.valid,
            "wt_errors": report.errors,
            "wt_output": out.to_dict(),
        }
        if not report.valid:
            chain_ok = False
        if out.destination_resolution_mode not in case.expect_modes:
            chain_ok = False
            step_rec["mode_mismatch"] = case.expect_modes
        if not dry_run and executor is not None:
            result = executor.execute(out, step, on_progress=lambda s: None)
            step_rec["exec"] = result.to_dict()
            program_ok = program_ok and bool(result.ok or result.ok is False and result.needs_escalation)
        record["steps"].append(step_rec)
    record["semantic_chain_pass"] = bool(chain_ok)
    record["program_action_pass"] = bool(program_ok)
    return record


def main() -> int:
    parser = argparse.ArgumentParser(description="v2 端到端语义链验收")
    parser.add_argument("--base", default="http://127.0.0.1:8766")
    parser.add_argument("--out", type=Path, default=PLUGIN_ROOT / "outputs" / "e2e_semantic_chain.json")
    parser.add_argument("--dry-run", action="store_true", help="只跑接地，不碰游戏")
    parser.add_argument("--wt-url", default="", help="本地 WT 推理地址（留空用确定性接地）")
    args = parser.parse_args()

    world = WorldData().load()
    service = WorldTranslatorV2Service(GroundedWorldIndex(world), endpoint_url=args.wt_url or None)
    rest = StardewRestClient(args.base)
    executor: Optional[StardewExecutorV2] = None
    live = False
    if not args.dry_run:
        try:
            rest.ping()
            world.update_live(rest.npcs_and_pets())
            executor = StardewExecutorV2(rest, world)
            live = True
        except StardewRestError as exc:
            print(f"[warn] 游戏没连上（{exc}），自动降级为 dry-run", flush=True)
    pet = world.pet()
    cases = build_cases(str((pet or {}).get("name") or "") or None)
    started = time.time()
    reports = [run_case(service, executor, rest, c, dry_run=not live) for c in cases]
    summary = {
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "live": live,
        "cases": len(reports),
        "semantic_chain_pass": sum(1 for r in reports if r.get("semantic_chain_pass")),
        "program_action_pass": sum(1 for r in reports if r.get("program_action_pass")),
        "elapsed_sec": round(time.time() - started, 1),
        "details": reports,
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"{'case':28s} {'wt_mode':36s} {'primitive':14s} chain  program")
    for r in reports:
        first = (r["steps"] or [{}])[0]
        print(f"{r['id']:28s} {str(first.get('wt_mode')):36s} {str(first.get('primitive')):14s} "
              f"{'PASS' if r.get('semantic_chain_pass') else 'FAIL':5s}  {'PASS' if r.get('program_action_pass') else 'FAIL'}")
    print(f"\n语义链通过 {summary['semantic_chain_pass']}/{summary['cases']}；报告：{args.out}")
    return 0 if summary["semantic_chain_pass"] == summary["cases"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
