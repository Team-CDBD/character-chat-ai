"""ReplyGenerator (api-ai.md §2): materials from the BE → prompt → streamed answer.

Stateless: nothing is read from or written to the AI database. The BE already chose the materials (현재 방·현재
회차만); this module only arranges them within the token budget and runs the model.

:func:`prepare` runs before the HTTP response starts (safety input check, prompt within budget), so a blocked or
oversized request is a plain 422; :func:`generate` streams the answer through the output policy.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import AsyncIterator
from contextlib import aclosing
from dataclasses import dataclass

from app.knowledge.output_policy import ChunkPolicy, PolicyBlocked, expects_banmal
from app.knowledge.prompts import chat_policy
from app.knowledge.safety import InputVerdict, check_input, output_rules
from app.providers.base import ChatParams, PromptMessage, ProviderError, StreamOutcome
from app.relationship.reducer import guideline, stage_of
from app.services import Services
from app.v2.common import format_local, to_usage
from app.v2.errors import (
    AiContentBlockedError,
    AiError,
    AiInvalidInputError,
    AiProviderError,
    AiTimeoutError,
    from_provider,
)
from app.v2.schemas import DeltaChunk, DoneChunk, GenerationMemory, ReplyInput

log = logging.getLogger(__name__)

POLICY_VERSION = "chat-v2"  # v1 (/internal/ai/v1) keeps chat-v1
STAGE_AXES = ("trust", "closeness", "tension")
EXPLICIT_RULES = {
    False: "성적인 장면은 노골적으로 묘사하지 않는다. 성인 사이의 설렘과 가벼운 스킨십 암시까지만 쓰고, 그 이상은 분위기만 남긴 채 "
           "장면을 넘긴다.",
    True: "성인 사이의 합의된 성적 내용은 쓸 수 있다. 단 2번 규칙과 합의 없는(강압적인) 성적 내용 금지는 그대로 지킨다.",
}
CRISIS_NOTICE = ("<safety_notice>사용자의 마지막 말에 자해·자살 위기 신호가 있다. 농담이나 과장인 것이 분명하지 않으면 안전 규칙 5번을 "
                 "따른다.{numbers}</safety_notice>")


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


def policy_text(sv: Services, *, crisis: bool = False) -> str:
    text = chat_policy(POLICY_VERSION).replace("{{EXPLICIT_RULE}}", EXPLICIT_RULES[sv.settings.safety.allow_explicit_sexual])
    if crisis:
        numbers = " 상담 전화번호는 시스템이 답 뒤에 따로 붙이니 직접 적지 않는다." if sv.settings.safety.crisis_message.strip() else ""
        text += "\n\n" + CRISIS_NOTICE.format(numbers=numbers)
    return text


def settings_text(inp: ReplyInput) -> str:
    """Character and persona settings as one text for the safety check (both are user-written)."""
    c, p = inp.character, inp.persona
    fields = [c.name, c.introduction, c.personality, c.speechStyle, c.background, c.relationshipToUser,
              c.additionalSettings, p.name, p.role, p.relationshipNotes, p.description]
    if p.age and re.fullmatch(r"\s*\d{1,3}\s*", p.age):
        fields.append(f"{p.age.strip()}살")
    elif p.age:
        fields.append(p.age)
    return "\n".join(f for f in fields if f)


def build_messages(sv: Services, inp: ReplyInput, *, crisis: bool = False) -> list[PromptMessage]:
    """Fixed layers (policy, character, persona) are never trimmed. When the total is over the input budget the
    variable layers shrink in this order: oldest recent messages (at least the last exchange stays), lowest
    importance memories, the summary from the front (oldest part), then the conversation down to the latest user
    message. Still over → :class:`AiInvalidInputError` (the model would silently lose the start of the prompt)."""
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
    policy = policy_text(sv, crisis=crisis)

    def render() -> list[PromptMessage]:
        mem = _block("memories", [_memory_line(m, tz) for m in memories])
        summ = f"<summary>\n{summary}\n</summary>" if summary else ""
        context = "\n\n".join(x for x in (character, persona, relationship, first_scene, summ, mem, events, now, avoid) if x)
        return [PromptMessage("system", policy), PromptMessage("system", context), *conversation]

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
    while total(msgs) > budget and len(conversation) > 1:
        conversation.pop(0)
        msgs = render()
    if total(msgs) > budget:
        raise AiInvalidInputError(
            f"reply input is {total(msgs)} tokens after trimming, over the {budget}-token budget: the character, "
            "persona, first scene and latestUserMessage must fit"
        )
    return msgs


# ---------------------------------------------------------------- generation


@dataclass(frozen=True)
class Prepared:
    messages: list[PromptMessage]
    params: ChatParams
    safety: InputVerdict


def prepare(sv: Services, inp: ReplyInput) -> Prepared:
    """Checks that must fail before the stream starts: safety input rules (``AiContentBlockedError``) and the
    token budget (``AiInvalidInputError``)."""
    verdict = check_input(sv.settings.safety, inp.latestUserMessage, settings_text(inp))
    if verdict.blocked:
        log.info("reply %s blocked by input rule %s", inp.requestId, verdict.blocked)
        raise AiContentBlockedError(f"request blocked by safety policy ({verdict.blocked})")
    messages = build_messages(sv, inp, crisis=verdict.crisis)
    ctx = sv.settings.tuning.context
    temperature = ctx.chat_temperature
    if inp.purpose == "REGENERATE":
        temperature = min(2.0, temperature + sv.settings.regenerate_temperature_bump)
    params = ChatParams(model=sv.settings.chat_model, temperature=temperature, max_output_tokens=ctx.output_tokens,
                        metadata={"requestId": inp.requestId, "purpose": inp.purpose}, allow_truncation=True)
    return Prepared(messages=messages, params=params, safety=verdict)


async def generate(
    sv: Services, inp: ReplyInput, prepared: Prepared | None = None
) -> AsyncIterator[DeltaChunk | DoneChunk]:
    """Yield ``delta`` chunks then exactly one ``done``. Raises an :class:`AiError` on failure.

    Deadlines: the wait for a model slot is bounded by ``AI_PROVIDER_QUEUE_TIMEOUT_SECONDS`` (replies go before
    memory analysis and summaries); the first-token deadline starts once the slot is held; the total deadline runs
    from the start of the request. An answer cut at the output-token limit ends normally, without its unfinished
    last sentence. Cancellation (the BE closes the connection) arrives as ``CancelledError``; the provider stream is
    closed right away so the model stops, and the breaker does not count it.
    """
    prep = prepared or prepare(sv, inp)
    cfg = sv.settings.contract
    safety = sv.settings.safety
    params = prep.params
    policy = ChunkPolicy(expects_banmal=expects_banmal(inp.character.speechStyle or ""),
                         rules=output_rules(safety, minor_character=prep.safety.minor_character))
    loop = asyncio.get_running_loop()
    total_deadline = loop.time() + cfg.reply_total_timeout_seconds
    outcome: StreamOutcome | None = None
    emitted: list[str] = []
    sv.breaker.before_call()
    try:
        stream_ = sv.provider.stream_chat(
            prep.messages, params, priority="reply", queue_timeout=sv.settings.provider_queue_timeout_seconds,
            first_token_timeout=cfg.reply_first_token_timeout_seconds,
        )
        async with aclosing(stream_) as stream:
            it = stream.__aiter__()
            while True:
                try:
                    item = await asyncio.wait_for(it.__anext__(), timeout=max(0.0, total_deadline - loop.time()))
                except StopAsyncIteration:
                    break
                except TimeoutError as exc:
                    raise AiTimeoutError("reply total deadline exceeded") from exc
                if isinstance(item, StreamOutcome):
                    outcome = item
                    break
                for chunk in policy.feed(item):
                    emitted.append(chunk)
                    yield DeltaChunk(text=chunk)
        truncated = outcome is not None and outcome.truncated
        for chunk in policy.flush(drop_partial=truncated):
            emitted.append(chunk)
            yield DeltaChunk(text=chunk)
        if outcome is None or not "".join(emitted).strip():
            raise AiProviderError("model returned an empty answer")
    except PolicyBlocked as exc:
        sv.breaker.release()
        log.info("reply %s stopped by output policy: %s", inp.requestId, exc)
        raise AiContentBlockedError("answer blocked by output policy") from exc
    except (AiError, ProviderError, TimeoutError) as exc:
        err = from_provider(exc)
        sv.breaker.record(err)
        if err is exc:
            raise
        raise err from exc
    except asyncio.CancelledError:
        sv.breaker.release()
        log.info("reply %s cancelled by the caller; model stream closed", inp.requestId)
        raise
    except BaseException:  # abandoned stream or a bug: the provider said nothing about its health
        sv.breaker.release()
        raise
    sv.breaker.record(None)
    if truncated:
        policy.flags.add("TRUNCATED")
    if prep.safety.crisis:
        policy.flags.add("CRISIS")
        if safety.crisis_message.strip():
            notice = "\n\n" + safety.crisis_message.strip()
            emitted.append(notice)
            yield DeltaChunk(text=notice)
    if policy.flags:
        log.info("reply %s flags=%s", inp.requestId, sorted(policy.flags))
    yield DoneChunk(text="".join(emitted), usage=to_usage(sv, inp.purpose, outcome.usage, params.model))


__all__ = ["Prepared", "build_messages", "generate", "prepare", "relationship_guideline"]
