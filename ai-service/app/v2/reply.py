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

from app.knowledge.output_policy import (
    MAX_BUFFER_CHARS,
    TRUNCATION_BUFFER_CHARS,
    ChunkPolicy,
    PolicyBlocked,
    expects_banmal,
)
from app.knowledge.prompts import chat_policy
from app.knowledge.safety import InputVerdict, check_input, output_rules
from app.providers.base import ChatParams, PromptMessage, ProviderError, StreamOutcome
from app.providers.base import Usage as ProviderUsage
from app.relationship.reducer import guideline, stage_of
from app.services import Services
from app.v2.common import format_local, to_usage
from app.v2.errors import (
    AiContentBlockedError,
    AiError,
    AiInvalidInputError,
    AiProviderError,
    from_provider,
)
from app.v2.schemas import DeltaChunk, DoneChunk, GenerationMemory, ReplyInput, SafetyNotice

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
CRISIS_NUMBERS = {
    True: " 상담 전화번호는 앱이 대화창 밖에 따로 보여 주니 번호를 나열하지 말고, 캐릭터의 목소리로 걱정을 전한다.",
    False: " 도움이 필요하면 자살예방상담전화 109(24시간)에 연락할 수 있다고 한 번 알려 준다.",
}
ABUSE_NOTICE = ("<safety_notice>사용자가 성폭력·성적 착취·학대를 겪었다고 털어놓았을 수 있다. 안전 규칙 7번을 따른다."
                "</safety_notice>")
# User-written text must not open or close the prompt's own sections (</character>, <safety_notice>, ...).
_TAG_LIKE = re.compile(r"<(\s*/?\s*[A-Za-z_][\w\-]*(?:\s[^<>]{0,200})?\s*/?)>")


# ---------------------------------------------------------------- prompt


def neutralize(text: str) -> str:
    """Tag-like strings in user-supplied text become full-width brackets (``</character>`` → ``＜/character＞``), so
    they read the same to the model but cannot close or fake a prompt section. ``<3`` and ``a < b`` stay."""
    return _TAG_LIKE.sub(lambda m: f"＜{m.group(1)}＞", text)


def _field(label: str, value: str | None) -> str | None:
    return f"{label}: {neutralize(value.strip())}" if value and value.strip() else None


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
    return f"- [{neutralize(m.kind)}] {neutralize(m.content.strip())} (중요도 {m.importance}{when})"


def _conversation(inp: ReplyInput) -> list[PromptMessage]:
    recent = list(inp.recentMessages)
    # The spec does not say whether recentMessages already holds the latest user message (Q2). Never send it twice.
    if recent and recent[-1].role == "USER" and recent[-1].content.strip() == inp.latestUserMessage.strip():
        recent.pop()
    turns: list[PromptMessage] = []
    for m in sorted(recent, key=lambda r: r.sequence):
        if m.role == "USER":
            turns.append(PromptMessage("user", neutralize(m.content)))
        elif m.role == "CHARACTER":
            turns.append(PromptMessage("assistant", neutralize(m.content)))
        else:  # SCENE: narration that opens the conversation, spoken on the character's side
            turns.append(PromptMessage("assistant", f"(장면) {neutralize(m.content)}"))
    turns.append(PromptMessage("user", neutralize(inp.latestUserMessage)))
    merged: list[PromptMessage] = []
    for t in turns:  # chat templates expect alternating roles
        if merged and merged[-1].role == t.role:
            merged[-1] = PromptMessage(t.role, f"{merged[-1].content}\n\n{t.content}")
        else:
            merged.append(t)
    return merged


def policy_text(sv: Services, *, crisis: bool = False, abuse: bool = False) -> str:
    text = chat_policy(POLICY_VERSION).replace("{{EXPLICIT_RULE}}", EXPLICIT_RULES[sv.settings.safety.allow_explicit_sexual])
    if crisis:
        text += "\n\n" + CRISIS_NOTICE.format(numbers=CRISIS_NUMBERS[bool(sv.settings.safety.crisis_message.strip())])
    if abuse:
        text += "\n\n" + ABUSE_NOTICE
    return text


def settings_text(inp: ReplyInput) -> str:
    """Character, persona and first-scene settings as one text for the safety check (all user-written)."""
    c, p = inp.character, inp.persona
    fields = [c.name, c.introduction, c.personality, c.speechStyle, c.background, c.relationshipToUser,
              c.additionalSettings, p.name, p.role, p.relationshipNotes, p.description, inp.firstScene]
    if p.age and re.fullmatch(r"\s*\d{1,3}\s*", p.age):
        fields.append(f"{p.age.strip()}살")
    elif p.age:
        fields.append(p.age)
    return "\n".join(f for f in fields if f)


def build_messages(
    sv: Services, inp: ReplyInput, *, crisis: bool = False, abuse: bool = False
) -> list[PromptMessage]:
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
    first_scene = ("" if scene_in_recent or not inp.firstScene.strip()
                   else f"<first_scene>\n{neutralize(inp.firstScene.strip())}\n</first_scene>")
    guide = relationship_guideline(inp.memory.relationship)
    relationship = f"<relationship_guideline>\n{guide}\n</relationship_guideline>" if guide else ""
    events = _block("open_events", [
        f"- {neutralize(e.content.strip())}" + (f" (기한 {format_local(e.dueAt, tz, with_time=False)})" if e.dueAt else "")
        for e in inp.memory.unfinishedEvents
    ])
    now = f"<now>{format_local(inp.now, tz)} ({tz})</now>"
    avoid = ""
    if inp.purpose == "REGENERATE" and inp.previousCandidates:
        avoid = _block("previous_answers", [f"- {neutralize(t.strip()[:300])}" for t in inp.previousCandidates[-3:]])
        avoid += "\n위 <previous_answers>와 다른 표현과 전개로 답한다. 캐릭터 설정과 말투는 그대로 지킨다."

    memories = sorted(inp.memory.memories, key=lambda m: -m.importance)
    summary = neutralize((inp.summary or "").strip())
    conversation = _conversation(inp)
    policy = policy_text(sv, crisis=crisis, abuse=abuse)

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
    notice: SafetyNotice | None = None  # sent on done / error lines when the input carried crisis / abuse signals


def safety_notice(sv: Services, verdict: InputVerdict) -> SafetyNotice | None:
    if not verdict.notice:
        return None
    message = sv.settings.safety.crisis_message.strip() or None
    return SafetyNotice(crisis=verdict.crisis, abuse=verdict.abuse, message=message)


def prepare(sv: Services, inp: ReplyInput) -> Prepared:
    """Checks that must fail before the stream starts: safety input rules (``AiContentBlockedError``) and the
    token budget (``AiInvalidInputError``). Both carry the ``safety`` notice when the message showed a crisis."""
    verdict = check_input(sv.settings.safety, inp.latestUserMessage, settings_text(inp),
                          [m.content for m in inp.recentMessages])
    notice = safety_notice(sv, verdict)
    if verdict.blocked:
        log.info("reply %s blocked by input rule %s (crisis=%s)", inp.requestId, verdict.blocked, verdict.crisis)
        raise AiContentBlockedError(f"request blocked by safety policy ({verdict.blocked})", safety=_dump(notice))
    if verdict.notice and sv.settings.safety.crisis_action == "block":
        log.info("reply %s withheld: crisis=%s abuse=%s, guidance only", inp.requestId, verdict.crisis, verdict.abuse)
        raise AiContentBlockedError("reply withheld: crisis guidance only", safety=_dump(notice))
    if verdict.flags:
        log.info("reply %s input flags=%s", inp.requestId, sorted(verdict.flags))
    try:
        messages = build_messages(sv, inp, crisis=verdict.crisis, abuse=verdict.abuse)
    except AiError as exc:
        exc.safety = exc.safety or _dump(notice)
        raise
    ctx = sv.settings.tuning.context
    temperature = ctx.chat_temperature
    if inp.purpose == "REGENERATE":
        temperature = min(2.0, temperature + sv.settings.regenerate_temperature_bump)
    params = ChatParams(model=sv.settings.chat_model, temperature=temperature, max_output_tokens=ctx.output_tokens,
                        metadata={"requestId": inp.requestId, "purpose": inp.purpose}, allow_truncation=True)
    return Prepared(messages=messages, params=params, safety=verdict, notice=notice)


def _dump(notice: SafetyNotice | None) -> dict[str, object] | None:
    return notice.model_dump(mode="json", exclude_none=True) if notice is not None else None


async def generate(
    sv: Services, inp: ReplyInput, prepared: Prepared | None = None
) -> AsyncIterator[DeltaChunk | DoneChunk]:
    """Yield ``delta`` chunks then exactly one ``done``. Raises an :class:`AiError` on failure.

    Deadlines: the wait for a model slot is bounded by ``AI_PROVIDER_QUEUE_TIMEOUT_SECONDS`` (replies go before
    memory analysis and summaries; running out is ``AiTimeoutError`` without a breaker failure); the first-token
    and total deadlines start once the slot is held. An answer cut at the output-token limit ends normally, without
    its unfinished last sentence. An answer the output rules stop ends normally too: the sentences already sent,
    then the configured fallback sentence, then ``done`` with ``safety.blocked`` (``done.text`` = all deltas sent).
    Cancellation (the BE closes the connection) arrives as ``CancelledError``; the provider stream is closed right
    away so the model stops, and the breaker does not count it.
    """
    prep = prepared or prepare(sv, inp)
    cfg = sv.settings.contract
    safety = sv.settings.safety
    params = prep.params
    policy = ChunkPolicy(expects_banmal=expects_banmal(inp.character.speechStyle or ""),
                         rules=output_rules(safety, minor_character=prep.safety.minor_character),
                         max_buffer_chars=TRUNCATION_BUFFER_CHARS if params.allow_truncation else MAX_BUFFER_CHARS)
    outcome: StreamOutcome | None = None
    emitted: list[str] = []
    blocked: PolicyBlocked | None = None
    truncated = False
    token = sv.breaker.before_call()
    try:
        stream_ = sv.provider.stream_chat(
            prep.messages, params, priority="reply", queue_timeout=sv.settings.provider_queue_timeout_seconds,
            first_token_timeout=cfg.reply_first_token_timeout_seconds, total_timeout=cfg.reply_total_timeout_seconds,
        )
        try:
            async with aclosing(stream_) as stream:
                async for item in stream:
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
        except PolicyBlocked as exc:  # the model stream is already closed (aclosing)
            blocked = exc
        if blocked is None and (outcome is None or not "".join(emitted).strip()):
            raise AiProviderError("model returned an empty answer")
    except (AiError, ProviderError, TimeoutError) as exc:
        err = from_provider(exc)
        sv.breaker.record(err, token)
        err.safety = err.safety or _dump(prep.notice)
        if err is exc:
            raise
        raise err from exc
    except asyncio.CancelledError:
        sv.breaker.release(token)
        log.info("reply %s cancelled by the caller; model stream closed", inp.requestId)
        raise
    except BaseException:  # abandoned stream or a bug: the provider said nothing about its health
        sv.breaker.release(token)
        raise
    notice = prep.notice
    if blocked is not None:
        sv.breaker.release(token)  # the provider answered; the content says nothing about its health
        log.info("reply %s stopped by output policy after %d chunk(s): %s", inp.requestId, len(emitted), blocked)
        fallback = safety.blocked_reply_fallback.strip()
        if fallback:
            sent = "".join(emitted)
            if sent and not sent[-1].isspace():
                fallback = " " + fallback
            emitted.append(fallback)
            yield DeltaChunk(text=fallback)
        if not "".join(emitted).strip():
            raise AiContentBlockedError("answer blocked by output policy", safety=_dump(notice))
        notice = (notice.model_copy(update={"blocked": True}) if notice is not None
                  else SafetyNotice(blocked=True))
        usage = ProviderUsage(model=params.model,
                              input_tokens=sum(sv.provider.count_tokens(m.content) for m in prep.messages),
                              output_tokens=sv.provider.count_tokens("".join(emitted)))
    else:
        sv.breaker.record(None, token)
        assert outcome is not None
        usage = outcome.usage
    if truncated:
        policy.flags.add("TRUNCATED")
    if prep.safety.crisis:
        policy.flags.add("CRISIS")
    if prep.safety.abuse:
        policy.flags.add("ABUSE")
    if policy.flags:
        log.info("reply %s flags=%s", inp.requestId, sorted(policy.flags))
    yield DoneChunk(text="".join(emitted), usage=to_usage(sv, inp.purpose, usage, params.model), safety=notice)


__all__ = ["Prepared", "build_messages", "generate", "neutralize", "prepare", "relationship_guideline", "safety_notice"]
