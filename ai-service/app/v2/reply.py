"""ReplyGenerator (api-ai.md §2): materials from the BE → prompt → streamed answer.

Stateless: nothing is read from or written to the AI database. The BE already chose the materials (현재 방·현재
회차만); this module only arranges them within the token budget and runs the model.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import aclosing

from app.knowledge.output_policy import ChunkPolicy, PolicyBlocked, expects_banmal
from app.knowledge.prompts import chat_policy
from app.providers.base import ChatParams, PromptMessage, ProviderError, StreamOutcome
from app.relationship.reducer import guideline, stage_of
from app.services import Services
from app.v2.common import format_local, to_usage
from app.v2.errors import AiContentBlockedError, AiError, AiProviderError, AiTimeoutError, from_provider
from app.v2.schemas import DeltaChunk, DoneChunk, GenerationMemory, ReplyInput

log = logging.getLogger(__name__)

POLICY_VERSION = "chat-v1"
STAGE_AXES = ("trust", "closeness", "tension")


# ---------------------------------------------------------------- prompt


def _field(label: str, value: str | None) -> str | None:
    return f"{label}: {value.strip()}" if value and value.strip() else None


def _block(tag: str, lines: list[str | None]) -> str:
    body = "\n".join(line for line in lines if line)
    return f"<{tag}>\n{body}\n</{tag}>" if body else ""


def relationship_guideline(values: dict[str, float]) -> str | None:
    """Numbers never reach the prompt (plan 핵심 결정 ⑥). The tone guide needs the three ADR-0005 axes on a
    0~100 scale; with other axes the prompt gets no relationship guide until the BE fixes the axes (Q7)."""
    if not all(axis in values for axis in STAGE_AXES):
        return None
    stage = stage_of(values["trust"], values["closeness"], values["tension"], previous=None)
    return guideline(stage)


def _memory_line(m: GenerationMemory, tz: str) -> str:
    when = f", {format_local(m.eventAt, tz, with_time=False)}" if m.eventAt is not None else ""
    return f"- [{m.kind}] {m.content.strip()} (중요도 {m.importance}{when})"


def _conversation(inp: ReplyInput) -> list[PromptMessage]:
    recent = list(inp.recentMessages)
    # The spec does not say whether recentMessages already holds the latest user message (Q2). Never send it twice.
    if recent and recent[-1].role == "USER" and recent[-1].content.strip() == inp.latestUserMessage.strip():
        recent.pop()
    turns: list[PromptMessage] = []
    for m in sorted(recent, key=lambda r: r.sequence):
        if m.role == "USER":
            turns.append(PromptMessage("user", m.content))
        elif m.role == "CHARACTER":
            turns.append(PromptMessage("assistant", m.content))
        else:  # SCENE: narration that opens the conversation, spoken on the character's side
            turns.append(PromptMessage("assistant", f"(장면) {m.content}"))
    turns.append(PromptMessage("user", inp.latestUserMessage))
    merged: list[PromptMessage] = []
    for t in turns:  # chat templates expect alternating roles
        if merged and merged[-1].role == t.role:
            merged[-1] = PromptMessage(t.role, f"{merged[-1].content}\n\n{t.content}")
        else:
            merged.append(t)
    return merged


def build_messages(sv: Services, inp: ReplyInput) -> list[PromptMessage]:
    """Fixed layers (policy, character, persona) are never trimmed. When the total is over the input budget the
    variable layers shrink in this order: oldest recent messages (at least the last exchange stays), lowest
    importance memories, then the summary is cut from the front (oldest part)."""
    tz = sv.settings.contract.timezone
    count = sv.provider.count_tokens
    budget = sv.settings.tuning.context.input_budget
    c, p = inp.character, inp.persona

    character = _block("character", [
        _field("이름", c.name), _field("소개", c.introduction), _field("성격", c.personality),
        _field("말투", c.speechStyle), _field("배경", c.background), _field("사용자와의 관계", c.relationshipToUser),
        _field("추가 설정", c.additionalSettings),
    ])
    persona = _block("persona", [
        _field("이름", p.name), _field("나이", p.age), _field("역할", p.role),
        _field("관계 메모", p.relationshipNotes), _field("설명", p.description),
    ])
    scene_in_recent = any(m.role == "SCENE" and m.content.strip() == inp.firstScene.strip() for m in inp.recentMessages)
    first_scene = "" if scene_in_recent or not inp.firstScene.strip() else f"<first_scene>\n{inp.firstScene.strip()}\n</first_scene>"
    guide = relationship_guideline(inp.memory.relationship)
    relationship = f"<relationship_guideline>\n{guide}\n</relationship_guideline>" if guide else ""
    events = _block("open_events", [
        f"- {e.content.strip()}" + (f" (기한 {format_local(e.dueAt, tz, with_time=False)})" if e.dueAt else "")
        for e in inp.memory.unfinishedEvents
    ])
    now = f"<now>{format_local(inp.now, tz)} ({tz})</now>"
    avoid = ""
    if inp.purpose == "REGENERATE" and inp.previousCandidates:
        avoid = _block("previous_answers", [f"- {t.strip()[:300]}" for t in inp.previousCandidates[-3:]])
        avoid += "\n위 <previous_answers>와 다른 표현과 전개로 답한다. 캐릭터 설정과 말투는 그대로 지킨다."

    memories = sorted(inp.memory.memories, key=lambda m: -m.importance)
    summary = (inp.summary or "").strip()
    conversation = _conversation(inp)
    policy_text = chat_policy(POLICY_VERSION)

    def render() -> list[PromptMessage]:
        mem = _block("memories", [_memory_line(m, tz) for m in memories])
        summ = f"<summary>\n{summary}\n</summary>" if summary else ""
        context = "\n\n".join(x for x in (character, persona, relationship, first_scene, summ, mem, events, now, avoid) if x)
        return [PromptMessage("system", policy_text), PromptMessage("system", context), *conversation]

    def total(msgs: list[PromptMessage]) -> int:
        return sum(count(m.content) for m in msgs)

    msgs = render()
    while total(msgs) > budget and len(conversation) > 2:
        conversation.pop(0)
        if conversation[0].role == "assistant" and len(conversation) > 2:
            conversation.pop(0)  # keep the window starting on a user turn when possible
        msgs = render()
    while total(msgs) > budget and memories:
        memories.pop()
        msgs = render()
    if total(msgs) > budget and summary:
        over = total(msgs) - budget
        keep = max(0, len(summary) - int(over * 2) - 1)  # chars ≈ tokens × 1.5; cut a bit more
        summary = summary[len(summary) - keep:] if keep else ""
        msgs = render()
    if total(msgs) > budget:
        log.warning("reply prompt is %d tokens, over the %d budget after trimming", total(msgs), budget)
    return msgs


# ---------------------------------------------------------------- generation


async def generate(sv: Services, inp: ReplyInput) -> AsyncIterator[DeltaChunk | DoneChunk]:
    """Yield ``delta`` chunks then exactly one ``done``. Raises an :class:`AiError` on failure.

    Cancellation (the BE closes the connection) arrives as ``CancelledError``; the provider stream is closed right
    away so the model stops, and the breaker does not count it.
    """
    cfg = sv.settings.contract
    sv.breaker.before_call()
    messages = build_messages(sv, inp)
    ctx = sv.settings.tuning.context
    temperature = ctx.chat_temperature
    if inp.purpose == "REGENERATE":
        temperature = min(2.0, temperature + sv.settings.regenerate_temperature_bump)
    params = ChatParams(model=sv.settings.chat_model, temperature=temperature, max_output_tokens=ctx.output_tokens,
                        metadata={"requestId": inp.requestId, "purpose": inp.purpose})
    policy = ChunkPolicy(expects_banmal=expects_banmal(inp.character.speechStyle or ""))
    loop = asyncio.get_running_loop()
    started = loop.time()
    first_deadline = started + cfg.reply_first_token_timeout_seconds
    total_deadline = started + cfg.reply_total_timeout_seconds
    outcome: StreamOutcome | None = None
    got_text = False
    try:
        async with aclosing(sv.provider.stream_chat(messages, params)) as stream:
            it = stream.__aiter__()
            while True:
                deadline = total_deadline if got_text else min(first_deadline, total_deadline)
                try:
                    item = await asyncio.wait_for(it.__anext__(), timeout=max(0.0, deadline - loop.time()))
                except StopAsyncIteration:
                    break
                except TimeoutError as exc:
                    what = "total" if got_text else "first-token"
                    raise AiTimeoutError(f"reply {what} deadline exceeded") from exc
                if isinstance(item, StreamOutcome):
                    outcome = item
                    break
                got_text = got_text or bool(item)
                for chunk in policy.feed(item):
                    yield DeltaChunk(text=chunk)
        for chunk in policy.flush():
            yield DeltaChunk(text=chunk)
        if outcome is None or not outcome.text.strip():
            raise AiProviderError("model returned an empty answer")
    except asyncio.CancelledError:
        log.info("reply %s cancelled by the caller; model stream closed", inp.requestId)
        raise
    except PolicyBlocked as exc:
        raise AiContentBlockedError("answer blocked by output policy") from exc
    except (AiError, ProviderError, TimeoutError) as exc:
        err = from_provider(exc)
        sv.breaker.record(err)
        if err is exc:
            raise
        raise err from exc
    sv.breaker.record(None)
    if policy.flags:
        log.info("reply %s flags=%s", inp.requestId, sorted(policy.flags))
    yield DoneChunk(text=outcome.text, usage=to_usage(sv, inp.purpose, outcome.usage, params.model))


__all__ = ["build_messages", "generate", "relationship_guideline"]
