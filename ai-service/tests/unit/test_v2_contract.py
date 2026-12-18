"""BE contract v2 (api-ai.md): reply stream, memory candidates, summary, usage, error names. No database needed."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx
import pytest

from app.config import ContractPolicy, Settings
from app.main import create_app
from app.providers.base import ProviderContentBlocked, ProviderError, ProviderTimeout
from app.providers.mock import MockProvider
from app.services import Services
from app.v2 import analysis, reply
from app.v2.common import parse_local
from app.v2.schemas import AnalysisInput, ReplyInput

TOKEN = "t"
KST = ZoneInfo("Asia/Seoul")
NOW = int(datetime(2026, 12, 7, 20, 0, tzinfo=KST).timestamp() * 1000)


def ms(y: int, m: int, d: int, h: int = 0) -> int:
    return int(datetime(y, m, d, h, tzinfo=KST).timestamp() * 1000)


def make_services(**overrides) -> Services:
    contract = overrides.pop("contract", {})
    settings = Settings(provider="mock", service_tokens=[TOKEN], contract=ContractPolicy(**contract), **overrides)
    return Services.create(settings, MockProvider())


@pytest.fixture
def sv() -> Services:
    return make_services()


@pytest.fixture
def mock(sv: Services) -> MockProvider:
    return sv.provider.provider  # type: ignore[return-value]


@pytest.fixture
async def client(sv: Services):
    app = create_app(sv)
    app.state.services = sv
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://ai",
                                 headers={"Authorization": f"Bearer {TOKEN}"}) as c:
        yield c


def reply_input(**overrides) -> dict:
    body = {
        "requestId": "gen-1",
        "purpose": "REPLY",
        "character": {
            "name": "서윤", "introduction": "카페 사장", "personality": "무뚝뚝하지만 다정함",
            "speechStyle": "반말", "background": None, "relationshipToUser": "단골 손님",
            "additionalSettings": None,
        },
        "persona": {"name": "민준", "age": "27", "role": "취준생", "relationshipNotes": None, "description": None},
        "firstScene": "비 오는 저녁, 카페 문이 열린다.",
        "summary": None,
        "recentMessages": [
            {"sequence": 0, "role": "SCENE", "content": "비 오는 저녁, 카페 문이 열린다."},
            {"sequence": 1, "role": "USER", "content": "안녕"},
            {"sequence": 2, "role": "CHARACTER", "content": "왔어? 앉아."},
            {"sequence": 3, "role": "USER", "content": "나 다음 주 금요일에 면접 있어"},
        ],
        "latestUserMessage": "나 다음 주 금요일에 면접 있어",
        "memory": {
            "relationship": {"trust": 60, "closeness": 55, "tension": 0},
            "memories": [{"kind": "USER_FACT", "content": "사용자는 라떼를 좋아한다.", "importance": 2, "eventAt": None}],
            "unfinishedEvents": [{"content": "이사 준비", "dueAt": ms(2026, 12, 20)}],
        },
        "now": NOW,
    }
    body.update(overrides)
    return body


async def read_stream(r: httpx.Response) -> list[dict]:
    return [json.loads(line) for line in r.text.splitlines() if line.strip()]


# ---------------------------------------------------------------- reply


async def test_reply_streams_deltas_then_one_done(client, mock):
    mock.reply_script = lambda _: "응. 면접이라고? 잘 될 거야. 긴장하지 마."
    r = await client.post("/internal/ai/v2/replies", json=reply_input())
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("application/x-ndjson")
    lines = await read_stream(r)
    assert [line["type"] for line in lines[:-1]] == ["delta"] * (len(lines) - 1)
    done = lines[-1]
    assert done["type"] == "done"
    assert "".join(line["text"] for line in lines[:-1]) == done["text"] == "응. 면접이라고? 잘 될 거야. 긴장하지 마."
    usage = done["usage"]
    assert set(usage) == {"purpose", "provider", "model", "inputTokens", "outputTokens", "cachedInputTokens"}
    assert usage["purpose"] == "REPLY" and usage["provider"] == "mock" and usage["inputTokens"] > 0


async def test_reply_prompt_uses_materials_without_numbers(sv, mock):
    inp = ReplyInput.model_validate(reply_input())
    msgs = reply.build_messages(sv, inp)
    system = msgs[1].content
    assert "서윤" in system and "민준" in system and "라떼" in system and "이사 준비" in system
    assert "<relationship_guideline>" in system
    assert "60" not in system.split("<relationship_guideline>")[1].split("</relationship_guideline>")[0]
    assert "2026-12-07(월) 20:00" in system
    # SCENE already in recent messages → no separate first_scene block; latest user message sent once
    assert "<first_scene>" not in system
    convo = msgs[2:]
    assert convo[-1].role == "user" and convo[-1].content == "나 다음 주 금요일에 면접 있어"
    assert sum("면접" in m.content for m in convo) == 1
    assert all(a.role != b.role for a, b in zip(convo, convo[1:], strict=False))


async def test_reply_trims_old_messages_but_keeps_character(sv):
    long = [{"sequence": i, "role": "USER" if i % 2 else "CHARACTER", "content": "가나다라마바사 " * 60}
            for i in range(1, 80)]
    inp = ReplyInput.model_validate(reply_input(recentMessages=long, latestUserMessage="마지막 말"))
    msgs = reply.build_messages(sv, inp)
    total = sum(sv.provider.count_tokens(m.content) for m in msgs)
    assert total <= sv.settings.tuning.context.input_budget
    assert "서윤" in msgs[1].content and msgs[-1].content.endswith("마지막 말")
    assert len(msgs) < 2 + len(long)


async def test_regenerate_sees_previous_candidates(sv):
    inp = ReplyInput.model_validate(reply_input(purpose="REGENERATE", previousCandidates=["잘 될 거야."]))
    assert "<previous_answers>" in reply.build_messages(sv, inp)[1].content


@pytest.mark.parametrize(
    ("exc", "name"),
    [(ProviderTimeout("slow"), "AiTimeoutError"), (ProviderError("500"), "AiProviderError"),
     (ProviderContentBlocked("filter"), "AiContentBlockedError")],
)
async def test_reply_errors_are_named(client, mock, exc, name):
    mock.fail_next = exc
    lines = await read_stream(await client.post("/internal/ai/v2/replies", json=reply_input()))
    assert lines[-1]["type"] == "error" and lines[-1]["error"] == name
    assert all(line["type"] != "done" for line in lines)


async def test_reply_first_token_deadline():
    sv = make_services(contract={"reply_first_token_timeout_seconds": 0.05})
    sv.provider.provider.chunk_delay = 0.5  # type: ignore[attr-defined]
    inp = ReplyInput.model_validate(reply_input())
    with pytest.raises(Exception) as info:
        async for _ in reply.generate(sv, inp):
            pass
    assert type(info.value).__name__ == "AiTimeoutError"


async def test_reply_cancel_stops_without_counting_a_failure():
    sv = make_services()
    sv.provider.provider.chunk_delay = 0.05  # type: ignore[attr-defined]
    sv.provider.provider.reply_script = lambda _: "가나다. " * 50  # type: ignore[attr-defined]
    inp = ReplyInput.model_validate(reply_input())
    got: list[str] = []

    async def consume() -> None:
        async for chunk in reply.generate(sv, inp):
            got.append(chunk.type)

    task = asyncio.create_task(consume())
    await asyncio.sleep(0.2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert "done" not in got
    assert sv.breaker.failures == 0
    assert sv.provider._slots.available == sv.settings.provider_max_concurrency  # model slot released


async def test_breaker_opens_after_repeated_provider_failures():
    sv = make_services(contract={"breaker_failure_threshold": 2, "breaker_open_seconds": 60})
    app = create_app(sv)
    app.state.services = sv
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://ai",
                                 headers={"Authorization": f"Bearer {TOKEN}"}) as c:
        for _ in range(2):
            sv.provider.provider.fail_next = ProviderError("down")  # type: ignore[attr-defined]
            await c.post("/internal/ai/v2/replies", json=reply_input())
        r = await c.post("/internal/ai/v2/replies", json=reply_input())
        assert r.status_code == 502 and r.json()["error"] == "AiProviderError"
        assert (await c.get("/internal/ai/v2/health")).json()["circuit"] == "open"


async def test_auth_and_validation_errors_use_contract_names(client):
    r = await client.post("/internal/ai/v2/replies", json=reply_input(), headers={"Authorization": "Bearer nope"})
    assert r.status_code == 401 and r.json()["error"] == "AiUnauthorizedError"
    bad = reply_input()
    del bad["latestUserMessage"]
    r = await client.post("/internal/ai/v2/replies", json=bad)
    assert r.status_code == 422 and r.json()["error"] == "AiInvalidInputError"
    assert "latestUserMessage" in r.json()["message"]


async def test_v1_validation_errors_keep_their_shape(client):
    r = await client.post("/internal/ai/v1/generations", json={})
    assert r.status_code == 422 and "detail" in r.json()


# ---------------------------------------------------------------- memory analysis


def analysis_input(**overrides) -> dict:
    body = {
        "scope": {"chatRoomId": "room-1", "conversationCycle": "conv-1"},
        "source": {
            "sourceRange": {"fromSequence": 13, "toSequence": 15},
            "answerSelections": {"msg-14": "gen-14"},
            "messages": [
                {"sequence": 13, "content": "요즘 취업 때문에 힘들어. 다음 주 금요일에 면접 있어", "role": "USER"},
                {"sequence": 14, "content": "그랬구나. 잘 될 거야.", "role": "CHARACTER"},
                {"sequence": 15, "content": "참, 저번에 말한 이사는 취소됐어", "role": "USER"},
            ],
        },
        "materials": {
            "relationship": {"trust": 50, "closeness": 40, "tension": 0},
            "memories": [{"id": "mem-1", "kind": "USER_FACT", "content": "사용자는 서울에 산다.", "importance": 3}],
            "unfinishedEvents": [{"id": "ev-1", "content": "이사 준비", "dueAt": None}],
        },
        "now": NOW,
    }
    body.update(overrides)
    return body


MODEL_ANSWER = {
    "memories": [
        {"kind": "SCHEDULE", "content": "사용자는 다음 주 금요일에 면접이 있다.", "importance": 9,
         "eventDate": "2026-12-18", "sourceSequence": 13, "supersedes": ["mem-unknown"],
         "unfinishedEvent": {"kind": "new", "tempRef": "x"}},
        {"kind": "USER_FACT", "content": "사용자는 캐릭터에게 위로받았다.", "importance": 2, "sourceSequence": 14},
        {"kind": "MOOD", "content": "기분", "importance": 1, "sourceSequence": 13},
        {"kind": "USER_FACT", "content": "사용자는 서울에 산다.", "importance": 3, "sourceSequence": 13},
        {"kind": "RELATIONSHIP_EVENT", "content": "사용자가 취업 고민을 털어놓았다.", "importance": 3,
         "sourceSequence": 99},
    ],
    "unfinishedEvents": [
        {"operation": "open", "tempRef": "x", "content": "면접 결과를 기다린다", "dueDate": "2026-12-18T15:00",
         "sourceSequence": 13},
        {"operation": "cancel", "id": "ev-1", "sourceSequence": 15},
        {"operation": "resolve", "id": "ev-1", "sourceSequence": 15},
        {"operation": "resolve", "id": "ev-404", "sourceSequence": 15},
    ],
    "relationshipDelta": {"delta": {"trust": 7, "romance": 2, "closeness": 0}, "reason": "고민을 털어놓았다",
                          "sourceSequence": 13},
}


def test_sanitize_keeps_valid_items_and_drops_the_rest():
    inp = AnalysisInput.model_validate(analysis_input())
    batch, dropped = analysis.sanitize(MODEL_ANSWER, inp, ContractPolicy())
    out = batch.model_dump(mode="json")
    assert out["memories"] == [{
        "tempRef": "m-1", "kind": "SCHEDULE", "content": "사용자는 다음 주 금요일에 면접이 있다.", "importance": 5,
        "eventAt": ms(2026, 12, 18), "unfinishedEvent": {"kind": "new", "tempRef": "e-1"},
        "sourceSequence": 13, "supersedes": [],
    }]
    assert out["unfinishedEvents"] == [
        {"operation": "open", "tempRef": "e-1", "content": "면접 결과를 기다린다", "dueAt": ms(2026, 12, 18, 15),
         "sourceSequence": 13},
        {"operation": "cancel", "id": "ev-1", "sourceSequence": 15},
    ]
    assert out["relationshipDelta"] == {"delta": {"trust": 3}, "reason": "고민을 털어놓았다", "sourceSequence": 13}
    reasons = " | ".join(dropped)
    for expected in ("USER_FACT not from a user message", "unknown kind", "duplicate of an existing memory",
                     "sourceSequence outside", "already closed", "unknown axis"):
        assert expected in reasons


def test_sanitize_caps_counts_and_tolerates_garbage():
    inp = AnalysisInput.model_validate(analysis_input())
    many = {"memories": [{"kind": "SHARED_EVENT", "content": f"함께 한 일 {i}", "importance": i % 5 + 1,
                          "sourceSequence": 14} for i in range(9)] + ["junk", None],
            "unfinishedEvents": "nope", "relationshipDelta": {"delta": "x"}}
    batch, _ = analysis.sanitize(many, inp, ContractPolicy(max_memories=3))
    assert [m.tempRef for m in batch.memories] == ["m-1", "m-2", "m-3"]
    assert all(m.importance >= 4 for m in batch.memories)
    assert batch.unfinishedEvents == [] and batch.relationshipDelta is None
    empty, _ = analysis.sanitize({}, inp, ContractPolicy())
    assert empty.model_dump() == {"memories": [], "unfinishedEvents": [], "relationshipDelta": None}


async def test_memory_analysis_endpoint(client, mock):
    seen: list[str] = []

    def script(messages):
        seen.append(messages[-1].content)
        return MODEL_ANSWER

    mock.json_scripts["extract-v2"] = script
    r = await client.post("/internal/ai/v2/memory-analyses", json=analysis_input())
    assert r.status_code == 200, r.text
    body = r.json()
    assert set(body) == {"candidates", "usage"}
    assert body["usage"]["purpose"] == "MEMORY_EXTRACTION"
    assert len(body["candidates"]["memories"]) == 1
    prompt = seen[0]
    assert "[13] (사용자)" in prompt and "[14] (캐릭터)" in prompt and "id=ev-1" in prompt
    assert "2026-12-07(월) 20:00" in prompt


async def test_memory_analysis_skips_model_for_small_talk(client, mock):
    calls: list[int] = []
    mock.json_scripts["extract-v2"] = lambda m: calls.append(1) or MODEL_ANSWER
    body = analysis_input(source={"sourceRange": {"fromSequence": 1, "toSequence": 2}, "messages": [
        {"sequence": 1, "content": "ㅋㅋㅋ", "role": "USER"}, {"sequence": 2, "content": "응", "role": "USER"}]})
    r = await client.post("/internal/ai/v2/memory-analyses", json=body)
    assert r.json()["candidates"] == {"memories": [], "unfinishedEvents": [], "relationshipDelta": None}
    assert r.json()["usage"]["inputTokens"] == 0 and calls == []


async def test_memory_analysis_rejects_messages_outside_range(client):
    body = analysis_input()
    body["source"]["sourceRange"] = {"fromSequence": 14, "toSequence": 15}
    r = await client.post("/internal/ai/v2/memory-analyses", json=body)
    assert r.status_code == 422 and r.json()["error"] == "AiInvalidInputError"


async def test_memory_analysis_provider_failure(client, mock):
    def boom(_):
        raise ProviderTimeout("slow")

    mock.json_scripts["extract-v2"] = boom
    r = await client.post("/internal/ai/v2/memory-analyses", json=analysis_input())
    assert r.status_code == 504 and r.json()["error"] == "AiTimeoutError"


def test_parse_local_dates():
    assert parse_local("2026-12-18", "Asia/Seoul") == ms(2026, 12, 18)
    assert parse_local("2026-12-18T15:00", "Asia/Seoul") == ms(2026, 12, 18, 15)
    assert parse_local("2026-12-18T06:00:00Z", "Asia/Seoul") == ms(2026, 12, 18, 15)
    assert parse_local(ms(2026, 1, 1), "Asia/Seoul") == ms(2026, 1, 1)
    for junk in (None, "", "다음 주", 5, True, "2026-13-40"):
        assert parse_local(junk, "Asia/Seoul") is None


# ---------------------------------------------------------------- summary


def summary_input(n: int = 4, text: str = "오늘 있었던 일 이야기") -> dict:
    return {"scope": {"chatRoomId": "room-1", "conversationCycle": "conv-1"}, "previousSummary": "처음 만났다.",
            "messages": [{"sequence": i, "role": "USER" if i % 2 else "CHARACTER", "content": f"{text} {i}"}
                         for i in range(10, 10 + n)]}


async def test_summary_covers_all_messages(client):
    r = await client.post("/internal/ai/v2/summaries", json=summary_input())
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["coveredToSequence"] == 13 and body["summary"]
    assert body["usage"]["purpose"] == "SUMMARY"


async def test_summary_covers_only_what_fits(client):
    r = await client.post("/internal/ai/v2/summaries", json=summary_input(200, "아주 긴 이야기 " * 40))
    covered = r.json()["coveredToSequence"]
    assert 10 <= covered < 209


async def test_summary_rejects_empty_answer(client, mock):
    mock.json_scripts["summary-v2"] = lambda _: {"summary": "  "}
    r = await client.post("/internal/ai/v2/summaries", json=summary_input())
    assert r.status_code == 502 and r.json()["error"] == "AiProviderError"
