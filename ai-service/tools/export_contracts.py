"""Regenerate contracts/ (OpenAPI, JSON Schemas, fixtures) from the Pydantic models.

    python -m tools.export_contracts          # write files
    python -m tools.export_contracts --check  # CI: fail if contracts/ is stale
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from pydantic import TypeAdapter

from app.api import schemas
from app.config import DEFAULT_BLOCKED_REPLY_FALLBACK, DEFAULT_CRISIS_MESSAGE
from app.main import create_app
from app.v2 import schemas as v2
from tools.mock_be import example_fixtures

ROOT = Path(__file__).resolve().parents[1] / "contracts"


def _dump(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=2, sort_keys=False) + "\n"


def build() -> dict[Path, str]:
    files: dict[Path, str] = {ROOT / "openapi.json": _dump(create_app().openapi())}
    models = {
        "GenerationRequest": schemas.GenerationRequest,
        "GenerationAccepted": schemas.GenerationAccepted,
        "GenerationResult": schemas.GenerationResult,
        "LifecycleAccepted": schemas.LifecycleAccepted,
        "LifecycleReceipt": schemas.LifecycleReceipt,
        "ConversationState": schemas.ConversationState,
        "ErrorBody": schemas.ErrorBody,
    }
    for name, model in models.items():
        files[ROOT / "schemas" / f"{name}.schema.json"] = _dump(model.model_json_schema(by_alias=True))
    files[ROOT / "schemas" / "LifecycleEvent.schema.json"] = _dump(
        TypeAdapter(schemas.LifecycleEvent).json_schema(by_alias=True)
    )
    for name, payload in example_fixtures().items():
        files[ROOT / "fixtures" / f"{name}.json"] = _dump(_stable(payload))
    # contract v2 (api-ai.md): stateless reply / memory analysis / summary
    v2_models = {
        "ReplyInput": v2.ReplyInput, "DeltaChunk": v2.DeltaChunk, "DoneChunk": v2.DoneChunk, "ErrorChunk": v2.ErrorChunk,
        "AnalysisInput": v2.AnalysisInput, "AnalysisResult": v2.AnalysisResult,
        "SummarizeInput": v2.SummarizeInput, "SummarizeResult": v2.SummarizeResult,
        "Usage": v2.Usage, "ErrorBody": v2.ErrorBody, "SafetyNotice": v2.SafetyNotice,
    }
    for name, model in v2_models.items():
        files[ROOT / "v2" / "schemas" / f"{name}.schema.json"] = _dump(model.model_json_schema())
    for name, payload in v2_fixtures().items():
        files[ROOT / "v2" / "fixtures" / f"{name}.json"] = _dump(payload)
    return files


def v2_fixtures() -> dict[str, Any]:
    """Example payloads, validated against the models so they cannot drift."""
    now = 1796641200000  # 2026-12-07 20:00 KST
    usage = {"purpose": "REPLY", "provider": "ollama", "model": "gemma4:12b", "inputTokens": 1830,
             "outputTokens": 42, "cachedInputTokens": 0}
    fixtures: dict[str, Any] = {
        "ReplyInput": {
            "requestId": "5d0c1a7e-8f61-4c39-9a0e-2b7d6f1e3c11", "purpose": "REPLY",
            "character": {"name": "서윤", "introduction": "골목 카페 사장", "personality": "무뚝뚝하지만 다정하다",
                          "speechStyle": "짧은 반말", "background": None, "relationshipToUser": "단골 손님",
                          "additionalSettings": None},
            "persona": {"name": "민준", "age": "27", "role": "취업 준비생", "relationshipNotes": None, "description": None},
            "firstScene": "비 오는 저녁, 카페 문이 열린다.",
            "summary": None,
            "recentMessages": [
                {"sequence": 0, "role": "SCENE", "content": "비 오는 저녁, 카페 문이 열린다."},
                {"sequence": 1, "role": "USER", "content": "안녕, 오늘도 라떼"},
                {"sequence": 2, "role": "CHARACTER", "content": "앉아. 금방 줄게."},
            ],
            "latestUserMessage": "나 다음 주 금요일에 면접 있어",
            "memory": {"relationship": {"trust": 55, "closeness": 48, "tension": 0},
                       "memories": [{"kind": "USER_FACT", "content": "사용자는 라떼를 좋아한다.", "importance": 2,
                                     "eventAt": None}],
                       "unfinishedEvents": []},
            "now": now,
        },
        "ReplyStream": {"lines": [
            {"type": "delta", "text": "면접? "}, {"type": "delta", "text": "…잘 될 거야."},
            {"type": "done", "text": "면접? …잘 될 거야.", "usage": usage},
        ]},
        "ReplyStreamCrisis": {"lines": [
            {"type": "delta", "text": "…무슨 일 있었어? "}, {"type": "delta", "text": "천천히 얘기해 줘. 나 여기 있어."},
            {"type": "done", "text": "…무슨 일 있었어? 천천히 얘기해 줘. 나 여기 있어.", "usage": usage,
             "safety": {"crisis": True, "abuse": False, "blocked": False, "message": DEFAULT_CRISIS_MESSAGE}},
        ]},
        "ReplyStreamBlocked": {"lines": [
            {"type": "delta", "text": "응. "}, {"type": "delta", "text": DEFAULT_BLOCKED_REPLY_FALLBACK},
            {"type": "done", "text": "응. " + DEFAULT_BLOCKED_REPLY_FALLBACK, "usage": usage,
             "safety": {"crisis": False, "abuse": False, "blocked": True}},
        ]},
        "ErrorBodyCrisisBlocked": {
            "error": "AiContentBlockedError", "message": "request blocked by safety policy (self_harm_method)",
            "safety": {"crisis": True, "abuse": False, "blocked": False, "message": DEFAULT_CRISIS_MESSAGE},
        },
        "ReplyStreamError": {"lines": [
            {"type": "delta", "text": "면접? "},
            {"type": "error", "error": "AiTimeoutError", "message": "reply total deadline exceeded"},
        ]},
        "AnalysisInput": {
            "scope": {"chatRoomId": "8a6e0f8e-1f7b-4d0c-9c43-5b8e2f9d7a10", "conversationCycle": "c3f1d2b4-0a9e-4e5f-8b7c-6d5e4f3a2b1c"},
            "source": {"sourceRange": {"fromSequence": 13, "toSequence": 14},
                       "answerSelections": {"0b9f6c1e-2d3a-4b5c-8e7f-1a2b3c4d5e6f": "7c6b5a49-3e2d-4c1b-9a8f-7e6d5c4b3a29"},
                       "messages": [{"sequence": 13, "content": "나 다음 주 금요일에 면접 있어", "role": "USER"},
                                    {"sequence": 14, "content": "면접? …잘 될 거야.", "role": "CHARACTER"}]},
            "materials": {"relationship": {"trust": 55, "closeness": 48, "tension": 0},
                          "memories": [{"id": "4e2a9d1c-7b3f-4c8e-9a6d-2f1e0b9c8a7d", "kind": "USER_FACT",
                                        "content": "사용자는 라떼를 좋아한다.", "importance": 2, "eventAt": None}],
                          "unfinishedEvents": []},
            "now": now,
        },
        "AnalysisResult": {
            "candidates": {
                "memories": [{"tempRef": "m-1", "kind": "SCHEDULE", "content": "사용자는 다음 주 금요일에 면접이 있다.",
                              "importance": 4, "eventAt": 1797519600000,
                              "unfinishedEvent": {"kind": "new", "tempRef": "e-1"}, "sourceSequence": 13,
                              "supersedes": []}],
                "unfinishedEvents": [{"operation": "open", "tempRef": "e-1", "content": "면접 결과를 기다린다",
                                      "dueAt": 1797519600000, "sourceSequence": 13}],
                "relationshipDelta": {"delta": {"trust": 1}, "reason": "처음으로 개인적인 고민을 털어놓았다",
                                      "sourceSequence": 13},
            },
            "usage": {**usage, "purpose": "MEMORY_EXTRACTION", "inputTokens": 912, "outputTokens": 120},
        },
        "SummarizeInput": {
            "scope": {"chatRoomId": "8a6e0f8e-1f7b-4d0c-9c43-5b8e2f9d7a10", "conversationCycle": "c3f1d2b4-0a9e-4e5f-8b7c-6d5e4f3a2b1c"},
            "previousSummary": None,
            "messages": [{"sequence": 1, "role": "USER", "content": "안녕, 오늘도 라떼"},
                         {"sequence": 2, "role": "CHARACTER", "content": "앉아. 금방 줄게."}],
        },
        "SummarizeResult": {"summary": "사용자는 비 오는 저녁 카페에 들러 늘 마시던 라떼를 주문했다.", "coveredToSequence": 2,
                            "usage": {**usage, "purpose": "SUMMARY", "inputTokens": 300, "outputTokens": 40}},
        "ErrorBody": {"error": "AiProviderError", "message": "model provider circuit is open after repeated failures"},
    }
    v2.ReplyInput.model_validate(fixtures["ReplyInput"])
    for line in fixtures["ReplyStream"]["lines"][:-1]:
        v2.DeltaChunk.model_validate(line)
    v2.DoneChunk.model_validate(fixtures["ReplyStream"]["lines"][-1])
    v2.ErrorChunk.model_validate(fixtures["ReplyStreamError"]["lines"][-1])
    for name in ("ReplyStreamCrisis", "ReplyStreamBlocked"):
        lines = fixtures[name]["lines"]
        assert "".join(line["text"] for line in lines[:-1]) == lines[-1]["text"]
        v2.DoneChunk.model_validate(lines[-1])
    v2.ErrorBody.model_validate(fixtures["ErrorBodyCrisisBlocked"])
    v2.AnalysisInput.model_validate(fixtures["AnalysisInput"])
    v2.AnalysisResult.model_validate(fixtures["AnalysisResult"])
    v2.SummarizeInput.model_validate(fixtures["SummarizeInput"])
    v2.SummarizeResult.model_validate(fixtures["SummarizeResult"])
    v2.ErrorBody.model_validate(fixtures["ErrorBody"])
    return fixtures


def _stable(payload: dict[str, Any]) -> dict[str, Any]:
    """Fixtures must not change on every run: pin random ids / timestamps."""
    p = json.loads(json.dumps(payload))
    if "eventId" in p:
        p["eventId"] = f"evt-{p['type']}-{p['aggregateSeq']}"
        p["occurredAt"] = "2026-11-13T23:10:00Z"
    if "deadlineAt" in p:
        p["deadlineAt"] = "2026-11-13T23:11:30Z"
    return p


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    stale = []
    for path, content in build().items():
        if args.check:
            if not path.exists() or path.read_text(encoding="utf-8") != content:
                stale.append(str(path))
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
    if stale:
        print("contracts/ is stale, run `python -m tools.export_contracts`:\n  " + "\n  ".join(stale))
        sys.exit(1)


if __name__ == "__main__":
    main()
