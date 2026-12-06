# -*- coding: utf-8 -*-
"""
WorldTranslator Service (Model 1: ~1B SFT 小型语言模型)
职责边界：
- 仅负责结合主 LLM 当前关注目标 (current_focus)，将原始地图与实体整理为精简 JSON。
- 不负责选择游戏行为，不参与操作执行链，严禁凭空推断路径可达性 (target_accessibility="unknown")。
- 必须通过 6 项程序硬校验后才允许交给主 LLM。
"""
from __future__ import annotations

import json
import urllib.request
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

from .map_manager import EntityManager, MapManager
from .schemas import WorldTranslatorInput, WorldTranslatorOutput


@dataclass
class ValidationReport:
    valid: bool
    errors: List[str]


class WorldTranslatorService:
    def __init__(
        self,
        endpoint_url: Optional[str] = None,
        model_name: str = "Qwen/Qwen3-1.7B",
    ) -> None:
        self.endpoint_url = endpoint_url  # 例如本地 vLLM / llama.cpp: http://127.0.0.1:8001/v1/chat/completions
        self.model_name = model_name

    def build_input(
        self,
        map_mgr: MapManager,
        ent_mgr: EntityManager,
        goal: str,
        intent_reason: str = "",
    ) -> WorldTranslatorInput:
        return WorldTranslatorInput(
            map=map_mgr.map_name,
            map_version=map_mgr.version,
            player={"position": list(map_mgr.player_pos)},
            current_focus={"goal": goal, "intent_reason": intent_reason},
            objects=[
                {
                    "id": o.id,
                    "type": o.type,
                    "name": o.name,
                    "position": list(o.position),
                    "state": o.state,
                    "interactable": o.interactable,
                    "destructible": o.destructible,
                }
                for o in map_mgr.objects.values()
            ],
            dynamic_entities=[
                {
                    "id": e.id,
                    "kind": e.kind,
                    "name": e.name,
                    "position": list(e.position),
                    "state": e.state,
                }
                for e in ent_mgr.entities.values()
            ],
        )

    def translate(
        self,
        map_mgr: MapManager,
        ent_mgr: EntityManager,
        goal: str,
        intent_reason: str = "",
    ) -> Tuple[WorldTranslatorOutput, ValidationReport]:
        wt_input = self.build_input(map_mgr, ent_mgr, goal, intent_reason)

        if self.endpoint_url:
            raw_out = self._call_local_1b_model(wt_input)
        else:
            raw_out = self._deterministic_fallback(wt_input)

        report = self.validate_output(map_mgr, ent_mgr, raw_out)
        if not report.valid:
            # 校验失败时安全退回程序级筛选，绝不把幻觉 JSON 喂给主 LLM
            safe_out = self._deterministic_fallback(wt_input)
            return safe_out, report
        return raw_out, report

    def _call_local_1b_model(self, wt_input: WorldTranslatorInput) -> WorldTranslatorOutput:
        sys_prompt = (
            "你是星露谷 WorldTranslator（环境信息转换器）。"
            "仅根据 current_focus 筛选输入中的真实物体和动态实体，输出严格 JSON。"
            "禁止编造实体 ID 或坐标；禁止猜测路径可达性，target_accessibility 必须固定为 \"unknown\"。"
        )
        json_schema = {
            "type": "object",
            "properties": {
                "map": {"type": "string"},
                "relevant_objects": {"type": "array"},
                "dynamic_entities_summary": {"type": "array"},
                "environment_summary": {
                    "type": "object",
                    "properties": {
                        "nearby_obstacles": {"type": "integer"},
                        "target_accessibility": {"type": "string", "enum": ["unknown"]},
                    },
                    "required": ["nearby_obstacles", "target_accessibility"],
                },
            },
            "required": ["map", "relevant_objects", "dynamic_entities_summary", "environment_summary"],
        }
        body = json.dumps(
            {
                "model": self.model_name,
                "temperature": 0.0,
                "response_format": {"type": "json_object"},
                # vLLM / llama.cpp 约束解码：把 JSON 语法错误压至 0%
                "guided_json": json_schema,
                "messages": [
                    {"role": "system", "content": sys_prompt},
                    {"role": "user", "content": json.dumps(wt_input.to_dict(), ensure_ascii=False)},
                ],
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            self.endpoint_url,  # type: ignore[arg-type]
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        content = data["choices"][0]["message"]["content"]
        parsed = json.loads(content)
        return WorldTranslatorOutput(
            map=str(parsed.get("map", wt_input.map)),
            relevant_objects=list(parsed.get("relevant_objects", [])),
            dynamic_entities_summary=list(parsed.get("dynamic_entities_summary", [])),
            environment_summary=dict(parsed.get("environment_summary", {})),
        )

    def _deterministic_fallback(self, wt_input: WorldTranslatorInput) -> WorldTranslatorOutput:
        goal = wt_input.current_focus.get("goal", "").lower()
        px, py = wt_input.player["position"]
        relevant = []
        nearby_obstacles = 0

        for obj in wt_input.objects:
            ox, oy = obj["position"]
            dist = abs(ox - px) + abs(oy - py)
            if not obj.get("interactable"):
                if dist <= 5:
                    nearby_obstacles += 1
                continue
            relevance = "medium" if dist <= 8 else "low"
            reason = "近距离可交互对象"
            if "wood" in goal and obj["type"] == "tree":
                relevance, reason = "high", "符合当前收集木材目标"
            elif "harvest" in goal and obj["type"] == "crop" and obj["state"] == "mature":
                relevance, reason = "high", "成熟可采收作物"
            elif obj.get("destructible") and ("revenge" in goal or "chest" in goal):
                relevance, reason = "medium", "潜在挡路可破坏障碍（是否破障由主 LLM 授权）"
                nearby_obstacles += 1

            if relevance in ("high", "medium"):
                relevant.append(
                    {
                        "id": obj["id"],
                        "type": obj["type"],
                        "position": obj["position"],
                        "state": obj["state"],
                        "relevance": relevance,
                        "reason": reason,
                    }
                )

        dyn = [
            {
                "id": e["id"],
                "name": e["name"],
                "position": e["position"],
                "relation": f"距离玩家 {abs(e['position'][0]-px)+abs(e['position'][1]-py)} 格 ({e['state']})",
            }
            for e in wt_input.dynamic_entities
        ]
        return WorldTranslatorOutput(
            map=wt_input.map,
            relevant_objects=relevant[:8],
            dynamic_entities_summary=dyn,
            environment_summary={
                "nearby_obstacles": nearby_obstacles,
                "target_accessibility": "unknown",  # 严禁编造可达性
            },
        )

    def validate_output(
        self,
        map_mgr: MapManager,
        ent_mgr: EntityManager,
        out: WorldTranslatorOutput,
    ) -> ValidationReport:
        """6 项程序硬校验：JSON Schema / 坐标存在 / 物体 ID 真实 / 状态一致 / 可达性诚实 / 反幻觉。"""
        errors: List[str] = []

        if out.environment_summary.get("target_accessibility") != "unknown":
            errors.append("违反诚实性约束：target_accessibility 必须为 unknown")

        for item in out.relevant_objects:
            oid = str(item.get("id", ""))
            pos = item.get("position", [-1, -1])
            if not (isinstance(pos, list) and len(pos) == 2 and map_mgr.in_bounds(pos[0], pos[1])):
                errors.append(f"坐标越界: {oid} @ {pos}")
            real_obj = map_mgr.objects.get(oid)
            if real_obj is None:
                errors.append(f"拦截模型幻觉物体 ID: {oid}")
                continue
            if list(real_obj.position) != list(pos):
                errors.append(f"物体坐标与真实地图不符: {oid}")
            if real_obj.state != item.get("state"):
                errors.append(f"物体状态不一致: {oid} (期望 {real_obj.state}, 得到 {item.get('state')})")

        for ent in out.dynamic_entities_summary:
            eid = str(ent.get("id", ""))
            if eid not in ent_mgr.entities:
                errors.append(f"拦截模型幻觉动态实体 ID: {eid}")

        return ValidationReport(valid=len(errors) == 0, errors=errors)
