from __future__ import annotations

import compileall
import hashlib
import json
import subprocess
import sys
import tempfile
from collections import Counter
from pathlib import Path

PLUGIN = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(PLUGIN), str(PLUGIN / "scripts" / "tools")]

import gen_wt_v31_intents as g  # noqa: E402
from agent.agent_controller import StardewAgentController  # noqa: E402
from agent.execution.services import run_service  # noqa: E402
from agent.grounding.wt_index import GroundedWorldIndex  # noqa: E402
from agent.grounding.wt_service import WorldTranslatorV3Service  # noqa: E402
from agent.grounding.wt_taxonomy import TEST_MAP_FAMILY, VAL_MAP_FAMILY  # noqa: E402
from agent.memory_manager import PluginMemoryManager  # noqa: E402
from agent.schemas_v2 import MacroPlanStep, TargetHint  # noqa: E402
from agent.world_data import get_world_data  # noqa: E402
from train.wt.common.eval_wt_v31_gates import evaluate  # noqa: E402
from wt_scenario_catalog import build_scenarios  # noqa: E402


def test_runtime() -> None:
    assert compileall.compile_dir(str(PLUGIN / "agent"), quiet=1)
    assert compileall.compile_dir(str(PLUGIN / "scripts" / "tools"), quiet=1)
    assert compileall.compile_dir(str(PLUGIN / "train" / "wt"), quiet=1)
    w = get_world_data()
    idx = GroundedWorldIndex(w)

    b = idx.build_brief_for_step(
        MacroPlanStep("s", "去升级背包", "location_activity", TargetHint("shop")),
        "FarmHouse", "sun", 1000,
    )
    shops = b.get("shops") or []
    assert any(s["map_name"] == "SeedShop" and s["counter"] == "backpack" and s["target_tile"] == [7, 18] for s in shops), shops
    assert any(s["map_name"] == "SeedShop" and s["counter"] == "general" and s["target_tile"] == [4, 18] for s in shops), shops
    assert any(s["map_name"] == "FishShop" and s["target_tile"] == [4, 5] for s in shops), shops
    assert any(s["map_name"] == "Saloon" and s["target_tile"] == [10, 19] for s in shops), shops

    for kind, expect_map in (("chest", "Farm"), ("tv", "FarmHouse"), ("crop", "Farm")):
        b2 = idx.build_brief_for_step(
            MacroPlanStep("s", "test", "location_activity", TargetHint(kind)),
            "Town", "sun", 1000,
        )
        arr = b2.get("chests") or b2.get("interactables") or b2.get("farm_plots") or []
        assert any(c["map_name"] == expect_map for c in arr), (kind, arr)

    class MockRest:
        def __init__(self) -> None:
            self.cmds = []

        def state(self):
            return {"meta": {
                "game": {"year": 1, "season": "spring", "day": 1, "time": 1000},
                "player": {"location": "Farm", "tile_x": 1, "tile_y": 1, "inventory_slots": 12, "used_slots": 2},
                "inventory": [], "farm": {}, "npcs": [], "pets": [], "menu": {},
            }}

        def command(self, tool, args, timeout=60.0, **kw):
            self.cmds.append((tool, args))
            return {"ok": True, "result": "ok"}

    rest = MockRest()
    mem = PluginMemoryManager(tempfile.mkdtemp(prefix="sd_v31_"))
    mem.start_day("Y1-spring-01", "10:00", "Farm")
    calls = []
    ctl = StardewAgentController(
        rest=rest, world=w, memory=mem,
        llm_chat_fn=lambda m: (calls.append(1), "{}")[1],
    )
    ctl.ledger.calls_today = ctl.max_llm_calls_day
    for mt, ex in (
        ("ShippingMenu", {}),
        ("LevelUpMenu", {"is_profession_chooser": False, "choices": []}),
        ("LetterViewerMenu", {"options": [], "letter": {"body": "hi"}}),
        ("Dialogue", {"is_question": False, "options": [], "text": "hi"}),
    ):
        ctl.macro_queue = [MacroPlanStep("s2", "去钓鱼", "location_activity", TargetHint("water_shore"))]
        ctl._handle_ui({"type": mt, "menu_seq": 1, **ex}, rest.state()["meta"])
        assert not calls and len(ctl.macro_queue) == 1, (mt, calls, len(ctl.macro_queue))
    assert ctl._can_ui_llm() and not ctl._can_main_llm()

    class MockExec:
        def __init__(self, r) -> None:
            self.rest = r

        def _meta(self): return self.rest.state()["meta"]
        def _map(self, m): return m["player"]["location"]
        def _pos(self, m): return (1, 1)
        def _travel(self, *a): return True
        def _walk_to(self, *a): return True
        def _adjacent_stand(self, *a): return (1, 1)
        def _find_chest(self, *a): return (70, 15)
        def _track(self, *a): return True
        def _ensure_at_shipping_bin(self, *a): return True
        def _command(self, tool, args, timeout=60.0): return self.rest.command(tool, args)

    ex = MockExec(rest)
    for cap, params in (
        ("craft", {"recipe": "Chest"}),
        ("cook", {"recipe": "Fried Egg"}),
        ("eat", {"item": "Parsnip"}),
        ("take_items", {"items": "Wood"}),
        ("care_animals", {"door": "open"}),
        ("give_gift", {"npc": "Penny", "item": "Melon"}),
        ("gift_info", {"npc": "Penny"}),
        ("donate_museum", {}),
        ("donate_bundles", {"check_only": True}),
        ("donate_bundles", {}),
        ("quest_board", {"accept": True}),
        ("check_crab_pots", {}),
        ("festival_action", {"action": "greet"}),
        ("go_map", {"map": "Farm"}),
    ):
        res = run_service(cap, params, ex, rest, w)
        assert res.ok, (cap, res)
    print("[PASS] runtime / brief / UI / services")


def test_v31_dataset_dryrun() -> None:
    scens = build_scenarios(None, str(PLUGIN / "datasets" / "wt_v3_facts.json"))
    tmp = Path(tempfile.mkdtemp(prefix="wt_v31_dry_"))
    idir, odir = tmp / "intents", tmp / "sft"
    idir.mkdir()
    odir.mkdir()

    pool_sizes = {}
    for sub in g.SUBTASKS:
        k, p = sub["kind"], sub["primitive"]
        fam = g.PRIMITIVE_FAMILY[p]
        if k == "shop":
            pool = [s for s in scens if s.get("tag") == "商店"] + [{"family": fam, "situation": s, "tag": "商店"} for s in g.SHOP_ESC]
        elif p == "none":
            pool = [s for s in scens if s.get("tag") == "节日" and s["family"] == "npc_interact"] + [{"family": fam, "situation": s, "tag": "升级"} for s in g.FESTIVAL_ESC]
        elif k == "pet":
            pool = [s for s in scens if s.get("tag") == "宠物"]
        elif k == "animal":
            pool = [s for s in scens if s.get("tag") == "动物" and s["family"] == "pet_animal"]
        else:
            base = [s for s in scens if s["family"] == fam and s.get("tag") != "升级"]
            if k == "npc":
                base = [s for s in base if s.get("tag") in ("好感", "日程", "闲聊", "村民")]
            if k == "crop" and p in ("harvest", "water_crops"):
                base = [s for s in base if s.get("tag") not in ("播种", "翻地")]
            if k == "exploration":
                base = [s for s in base if s.get("tag") != "采集"]
            if k == "chest" and p == "store_items":
                base = [s for s in base if s.get("tag") not in ("任务", "整理")]
            tm = {"machine": "机器", "tv": "电视", "forage": "采集"}
            pm = {"plant_seeds": "播种", "till_area": "翻地", "use_tool": "树桩", "tidy_backpack": "整理"}
            if k in tm:
                base = [s for s in scens if s.get("tag") == tm[k]] or base
            elif p in pm:
                base = [s for s in scens if s.get("tag") == pm[p]] or base
            pool = base
        pool_sizes[f"{k}__{p}"] = len(pool)
        assert len(pool) >= 10, (k, p, len(pool))
        if p == "none":
            assert not any("卖掉换钱" in s["situation"] for s in pool)
        need = max(25, int(sub["quota"] * 0.05) + 25)
        rows = []
        for i in range(need):
            sc = pool[i % len(pool)]["situation"]
            rows.append({
                "text": f"{sc[:24]}_{i}", "primitive": p, "kind": k, "family": fam,
                "scenario_id": hashlib.md5(sc.encode("utf-8")).hexdigest()[:10],
                "required_weather": g.infer_weather(sc), "required_map": g.infer_map(sc),
                "requires_escalation": p == "none",
            })
        (idir / f"{k}__{p}.jsonl").write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows), encoding="utf-8")

    print("[PASS] 25 subtask scenario pools:", min(pool_sizes.items(), key=lambda x: x[1]))
    proc = subprocess.run(
        [sys.executable, str(PLUGIN / "scripts" / "tools" / "build_wt_v31_dataset.py"),
         "--intents-dir", str(idir), "--out-dir", str(odir), "--quota-scale", "0.05"],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    if proc.returncode != 0:
        print(proc.stdout[-2000:])
        print(proc.stderr[-2000:])
        raise SystemExit(proc.returncode)

    tr = [json.loads(l) for l in (odir / "train.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
    va = [json.loads(l) for l in (odir / "val.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
    te = [json.loads(l) for l in (odir / "test.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
    for r in tr:
        dm = (r["gold"]["destination"] or {}).get("map_name") or ""
        assert r["map"] not in (VAL_MAP_FAMILY | TEST_MAP_FAMILY) and dm not in (VAL_MAP_FAMILY | TEST_MAP_FAMILY), (r["map"], dm)
        assert not str(r["map"]).startswith("level_") and not str(dm).startswith("level_")

    all_rows = tr + va + te
    shop_rows = [r for r in all_rows if r["kind"] == "shop"]
    shop_stats = Counter((r["gold"]["destination_resolution_mode"], r["gold"]["destination"]["map_name"], r["gold"]["destination"]["area_type"]) for r in shop_rows)
    cross_kinds = Counter(r["kind"] for r in all_rows if r["gold"]["destination_resolution_mode"] == "cross_map_known_entity")
    print("[INFO] splits:", len(tr), len(va), len(te))
    print("[INFO] shop top:", shop_stats.most_common(8))
    print("[INFO] cross kinds:", dict(sorted(cross_kinds.items())))
    assert any(a == "shop_backpack" for _, _, a in shop_stats), shop_stats
    assert any(m == "escalate_to_main_llm" for m, _, _ in shop_stats), shop_stats
    assert len(cross_kinds) >= 12, cross_kinds

    preds = [{"id": r["id"], "wt_input": r["wt_input"], "gold": r["gold"],
              "pred": r["gold"], "raw_text": json.dumps(r["gold"], ensure_ascii=False)} for r in te]
    ok, rep = evaluate(preds, WorldTranslatorV3Service(GroundedWorldIndex(get_world_data())))
    print("[INFO] gate:", ok, "validate_rate:", rep["real_validate_output_rate"], "failures:", rep["failures"])
    assert ok, rep["failures"]
    print("[PASS] WT v3.1 dry-run & gold-as-pred gates")


if __name__ == "__main__":
    test_runtime()
    test_v31_dataset_dryrun()
