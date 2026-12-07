# -*- coding: utf-8 -*-
"""一次真实循环的完整取证（用生产代码的真实 prompt，不复制粘贴）：

  主 LLM（真实 deepseek 调用）→ WT v2 接地 → 执行器(MD) → 游戏

输出 outputs/trace/<时间戳>_trace.json + 控制台可读日志。
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

PLUGIN = Path(__file__).resolve().parents[1]
WORKSPACE = PLUGIN.parents[1]
sys.path.insert(0, str(PLUGIN))

from agent.agent_controller import StardewAgentController  # noqa: E402
from agent.executor_v2 import StardewExecutorV2  # noqa: E402
from agent.move_decision_v3 import MoveDecisionRunnerV3, MoveDecisionV3Service  # noqa: E402
from agent.rest_client import StardewRestClient  # noqa: E402
from agent.world_data import WorldData  # noqa: E402
from agent.world_translator_v2 import GroundedWorldIndex, WorldTranslatorV2Service  # noqa: E402

SAVE = "Test_453649310"
OUT = PLUGIN / "outputs" / "trace"


def build_llm():
    import yaml
    from openai import OpenAI

    cfg = yaml.safe_load((WORKSPACE / "config.yml").read_text(encoding="utf-8"))
    entry = (cfg.get("llm") or {}).get("deepseek") or {}
    client = OpenAI(api_key=entry["api_key"], base_url=entry["base_url"])
    model = entry.get("model") or "deepseek-flash"
    usage = {}

    def chat(messages):
        t0 = time.time()
        resp = client.chat.completions.create(model=model, messages=messages, temperature=0.4,
                                              max_tokens=1600)
        u = resp.usage
        usage.update({"prompt_tokens": getattr(u, "prompt_tokens", None),
                      "completion_tokens": getattr(u, "completion_tokens", None),
                      "total_tokens": getattr(u, "total_tokens", None),
                      "elapsed_sec": round(time.time() - t0, 2)})
        usage["raw_content"] = resp.choices[0].message.content or ""
        return resp.choices[0].message.content or ""

    return chat, model, usage


def main() -> int:
    intent = sys.argv[1] if len(sys.argv) > 1 else "去农场水边钓鱼 3 次"
    OUT.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    trace: dict = {"intent": intent}

    rest = StardewRestClient()
    if not rest.ping().get("save"):
        rest.load(SAVE)
        for _ in range(40):
            try:
                if rest.state().get("ready"):
                    break
            except Exception:  # noqa: BLE001
                pass
            time.sleep(1.0)

    world = WorldData().load()
    wt = WorldTranslatorV2Service(GroundedWorldIndex(world),
                                  endpoint_url="http://127.0.0.1:8089/v1/chat/completions",
                                  model_name="qwen3-1.7b-wt")
    ex = StardewExecutorV2(rest, world)
    md = MoveDecisionV3Service(world, str(PLUGIN / "checkpoints" / "movedecision_v3" / "movedecision_2d.onnx"))
    ex.bind_move(MoveDecisionRunnerV3(rest, world, md))
    chat, model_name, usage = build_llm()

    captured: dict = {}

    def recording_chat(messages):
        captured["messages"] = messages
        t0 = time.time()
        text = chat(messages)
        captured["elapsed_sec"] = round(time.time() - t0, 2)
        captured["usage"] = {k: v for k, v in usage.items() if k != "raw_content"}
        captured["raw_output"] = text
        return text

    ctl = StardewAgentController(rest, world, wt, ex, memory=None, llm_chat_fn=recording_chat,
                                 poll_interval=1.0, config={})
    t0 = time.time()
    ctl._request_macro_plan(user_intent=intent)
    trace["main_llm"] = {
        "model": model_name,
        "elapsed_sec": round(time.time() - t0, 2),
        "messages": captured.get("messages"),
        "usage": captured.get("usage"),
        "raw_output": captured.get("raw_output"),
        "plan": ctl.macro.model_dump() if ctl.macro is not None and hasattr(ctl.macro, "model_dump") else None,
        "parse_error": ctl.last_error,
        "ledger": ctl.ledger.summary(),
    }
    print("[llm] usage:", json.dumps(captured.get("usage"), ensure_ascii=False), flush=True)
    print("[llm] 输出:", (captured.get("raw_output") or "")[:400], flush=True)

    steps = list(ctl.macro_queue)
    if not steps:
        print("[llm] 没有可执行计划步", flush=True)
    else:
        step = steps[0]
        m = rest.state().get("meta") or {}
        p = m.get("player") or {}
        g = m.get("game") or {}
        loc = str(p.get("location"))
        pos = (int(p.get("tile_x") or 0), int(p.get("tile_y") or 0))
        payload = rest.location(loc) or {}
        local_objects = [{"id": f"obj:{o.get('name')}", "name": o.get("name"), "x": o.get("x"), "y": o.get("y")}
                         for o in (payload.get("objects") or [])[:16]]
        entities = [{"id": f"npc:{n.get('name')}", "name": n.get("name"), "x": n.get("x"), "y": n.get("y")}
                    for n in (m.get("npcs") or [])]
        inv = [str(i.get("name")) for i in (m.get("inventory") or []) if i.get("name")]
        free = max(0, int(p.get("inventory_slots") or 36) - int(p.get("used_slots") or 0))
        extra = {"free_slots": free}
        wt_input = wt.build_input(step, loc, pos, "sun", int(g.get("time") or 600), inv,
                                  local_objects, entities, extra)
        t1 = time.time()
        out, report = wt.ground_step(step, loc, pos, "sun", int(g.get("time") or 600), inv,
                                     local_objects, entities, extra)
        trace["wt"] = {
            "step": step.model_dump() if hasattr(step, "model_dump") else str(step),
            "input": wt_input,
            "elapsed_sec": round(time.time() - t1, 2),
            "mode": wt.last_mode,
            "valid": report.valid,
            "errors": report.errors,
            "output": out.model_dump() if hasattr(out, "model_dump") else str(out),
        }
        print(f"[wt] {trace['wt']['elapsed_sec']}s mode={wt.last_mode} valid={report.valid} "
              f"四态={out.destination_resolution_mode} 目的地={out.destination.map_name} "
              f"tile={out.destination.target_tile} 原语={out.arrival_action.primitive_cmd}", flush=True)

        t2 = time.time()
        progress: list[str] = []

        def on_progress(msg: str) -> None:
            progress.append(msg)
            print(f"  [exec] {msg}", flush=True)

        res = ex.execute(out, step, on_progress=on_progress)
        trace["exec"] = {
            "elapsed_sec": round(time.time() - t2, 2),
            "ok": res.ok, "message": res.message, "travel_legs": res.travel_legs,
            "steps": res.steps, "needs_escalation": res.needs_escalation,
            "escalation_reason": res.escalation_reason, "progress": progress,
        }
        p2 = ((rest.state().get("meta") or {}).get("player") or {})
        trace["exec"]["final"] = {"location": p2.get("location"),
                                  "tile": [p2.get("tile_x"), p2.get("tile_y")],
                                  "used_slots": p2.get("used_slots")}
        print(f"[exec] ok={res.ok} steps={res.steps} 用时 {trace['exec']['elapsed_sec']}s "
              f"msg={res.message[:160]}", flush=True)

    path = OUT / f"{stamp}_trace.json"
    path.write_text(json.dumps(trace, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"file": str(path)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
