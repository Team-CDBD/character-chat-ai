"""MemoryAnalyzer (api-ai.md §3): confirmed messages + current materials → CandidateBatch.

The BE validates the batch and throws the **whole** batch away when any item breaks a rule. So the model's raw
answer goes through :func:`sanitize`, which drops (never invents) offending items and repairs only what is
mechanical (tempRef numbering, clamping importance and deltas, date → epoch ms). The model never sees epoch numbers
or decides ids; code does (plan 핵심 결정 ③ "모델은 제안, 코드가 결정").
"""

from __future__ import annotations

import logging
import math
from typing import Any

from app.config import ContractPolicy
from app.knowledge.prompts import load
from app.memory.prefilter import has_promise_signal, worth_extracting
from app.providers.base import ChatParams, PromptMessage, ProviderError
from app.services import Services
from app.v2.common import format_local, json_input_budget, now_ms, parse_local, to_usage
from app.v2.errors import AiError, AiInvalidInputError, AiProviderError, from_provider
from app.v2.schemas import (
    MEMORY_KINDS,
    ActiveMemory,
    AnalysisInput,
    AnalysisResult,
    CandidateBatch,
    CloseEventOp,
    ExistingEventRef,
    MemoryCandidate,
    NewEventRef,
    OpenEvent,
    OpenEventOp,
    RelationshipDelta,
)

log = logging.getLogger(__name__)
PROMPT = "extract-v2"
MAX_OUTPUT_TOKENS = 1200


def check_input(inp: AnalysisInput) -> None:
    r = inp.source.sourceRange
    if r.fromSequence > r.toSequence:
        raise AiInvalidInputError("sourceRange.fromSequence is after toSequence")
    outside = [m.sequence for m in inp.source.messages if not r.fromSequence <= m.sequence <= r.toSequence]
    if outside:
        raise AiInvalidInputError(f"messages outside sourceRange: {outside[:5]}")


def needs_model(inp: AnalysisInput, min_chars: int) -> bool:
    """Pre-filter (plan §07): skip the model when nothing in the range can hold a memory. With speaker roles user
    lines count, and so does a character line with a time / promise signal (``has_promise_signal``, narrower than the
    user-line signals) that a later user line answers ("내일 7시에 영화 볼래?" + "응 좋아" is a promise; "오빠 왔어?
    보고 싶었어!" + "ㅇㅇ" is not). Without roles every line is checked."""
    msgs = inp.source.messages
    if not any(m.role for m in msgs):
        return any(worth_extracting(m.content, "", min_chars=min_chars) for m in msgs)
    users = [m for m in msgs if m.role == "USER"]
    if any(worth_extracting(m.content, "", min_chars=min_chars) for m in users):
        return True
    return any(
        m.role == "CHARACTER" and has_promise_signal(m.content) and any(u.sequence > m.sequence for u in users) for m in msgs
    )


def axes_of(inp: AnalysisInput, cfg: ContractPolicy) -> list[str]:
    return list(inp.materials.relationship) or list(cfg.relationship_axes)


def build_messages(
    inp: AnalysisInput,
    cfg: ContractPolicy,
    now: int,
    memories: list[ActiveMemory] | None = None,
    open_events: list[OpenEvent] | None = None,
) -> list[PromptMessage]:
    tz = cfg.timezone
    speaker = {"USER": "사용자", "CHARACTER": "캐릭터", "SCENE": "장면", None: "?"}
    lines = [f"[{m.sequence}] ({speaker[m.role]}) {m.content}" for m in sorted(inp.source.messages, key=lambda m: m.sequence)]
    mems = [f"- id={m.id} [{m.kind}] {m.content}" for m in (inp.materials.memories if memories is None else memories)]
    events = [
        f"- id={e.id} {e.content}" + (f" (기한 {format_local(e.dueAt, tz, with_time=False)})" if e.dueAt else "")
        for e in (inp.materials.unfinishedEvents if open_events is None else open_events)
    ]
    rel = ", ".join(f"{k}={v:g}" for k, v in inp.materials.relationship.items()) or ", ".join(
        f"{k}=(초기값)" for k in cfg.relationship_axes)
    limits = (f"중요도 {cfg.importance_min}~{cfg.importance_max} 정수, 관계 변화량 축별 ±{cfg.relationship_max_delta} 정수, "
              f"기억 최대 {cfg.max_memories}개, 사건 연산 최대 {cfg.max_event_operations}개")
    user = "\n".join([
        f"<now>{format_local(now, tz)} ({tz})</now>",
        f"<relationship>{rel}</relationship>",
        f"<limits>{limits}</limits>",
        "<active_memories>", *(mems or ["(없음)"]), "</active_memories>",
        "<open_events>", *(events or ["(없음)"]), "</open_events>",
        "<messages>", *lines, "</messages>",
    ])
    return [PromptMessage("system", load(PROMPT)), PromptMessage("user", user)]


def fit_messages(sv: Services, inp: AnalysisInput, now: int) -> list[PromptMessage]:
    """Prompt within the input budget. Over it, active memories go first (lowest importance, then the last
    listed), then open events (last listed first); the model can then not supersede or close what it no longer
    sees, which only costs a missed update. Messages are never cut: if they alone do not fit, the BE must send a
    smaller range (:class:`AiInvalidInputError`)."""
    cfg = sv.settings.contract
    budget = json_input_budget(sv, MAX_OUTPUT_TOKENS)
    memories = sorted(inp.materials.memories, key=lambda m: -(m.importance if m.importance is not None else -1))
    events = list(inp.materials.unfinishedEvents)

    def total(msgs: list[PromptMessage]) -> int:
        return sum(sv.provider.count_tokens(m.content) for m in msgs)

    msgs = build_messages(inp, cfg, now, memories, events)
    if total(msgs) <= budget:
        return msgs
    if total(build_messages(inp, cfg, now, [], [])) > budget:
        raise AiInvalidInputError(f"source messages do not fit the {budget}-token analysis budget; send fewer messages")
    while memories and total(msgs) > budget:
        memories.pop()
        msgs = build_messages(inp, cfg, now, memories, events)
    while events and total(msgs) > budget:
        events.pop()
        msgs = build_messages(inp, cfg, now, memories, events)
    log.info("analysis %s: left out %d memories and %d open events to fit the budget", inp.scope.chatRoomId,
             len(inp.materials.memories) - len(memories), len(inp.materials.unfinishedEvents) - len(events))
    return msgs


# ---------------------------------------------------------------- sanitize


def _text(v: Any) -> str:
    return v.strip() if isinstance(v, str) else ""


def _int(v: Any) -> int | None:
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v
    if isinstance(v, float) and v.is_integer():
        return int(v)
    if isinstance(v, str) and v.strip().lstrip("+-").isdigit():
        return int(v.strip())
    return None


def _list(v: Any) -> list[Any]:
    return v if isinstance(v, list) else []


def sanitize(raw: dict[str, Any], inp: AnalysisInput, cfg: ContractPolicy) -> tuple[CandidateBatch, list[str]]:
    """Return a batch that passes the api-ai.md §3 rules, and the list of reasons items were dropped."""
    dropped: list[str] = []
    tz = cfg.timezone
    roles = {m.sequence: m.role for m in inp.source.messages}
    valid_seq = set(roles)
    active_ids = {m.id for m in inp.materials.memories}
    active_texts = {" ".join(m.content.split()) for m in inp.materials.memories}
    open_ids = {e.id for e in inp.materials.unfinishedEvents}

    def seq_ok(v: Any) -> int | None:
        s = _int(v)
        return s if s is not None and s in valid_seq else None

    # -- unfinished events first: memories may point at new ones
    ops: list[OpenEventOp | CloseEventOp] = []
    ref_map: dict[str, str] = {}  # model tempRef → canonical "e-N"
    closed: set[str] = set()
    for i, item in enumerate(_list(raw.get("unfinishedEvents"))):
        if not isinstance(item, dict):
            dropped.append(f"event[{i}]: not an object")
            continue
        op = item.get("operation")
        seq = seq_ok(item.get("sourceSequence"))
        if seq is None:
            dropped.append(f"event[{i}]: sourceSequence outside the range")
            continue
        if op == "open":
            content = _text(item.get("content"))
            model_ref = _text(item.get("tempRef")) or f"_anon{i}"
            if not content or len(content) > cfg.event_content_max_chars:
                dropped.append(f"event[{i}]: empty or too long content")
                continue
            if model_ref in ref_map:
                dropped.append(f"event[{i}]: duplicate tempRef {model_ref}")
                continue
            if len(ops) >= cfg.max_event_operations:
                dropped.append(f"event[{i}]: over max_event_operations")
                continue
            ref = f"e-{sum(isinstance(o, OpenEventOp) for o in ops) + 1}"
            ref_map[model_ref] = ref
            due = parse_local(item.get("dueAt", item.get("dueDate")), tz)
            ops.append(OpenEventOp(tempRef=ref, content=content, dueAt=due, sourceSequence=seq))
        elif op in ("resolve", "cancel"):
            eid = _text(item.get("id"))
            if eid not in open_ids or eid in closed:
                dropped.append(f"event[{i}]: {op} of unknown or already closed id")
                continue
            if len(ops) >= cfg.max_event_operations:
                dropped.append(f"event[{i}]: over max_event_operations")
                continue
            closed.add(eid)
            ops.append(CloseEventOp(operation=op, id=eid, sourceSequence=seq))
        else:
            dropped.append(f"event[{i}]: unknown operation {op!r}")

    # -- memories
    memories: list[MemoryCandidate] = []
    seen: set[str] = set()
    for i, item in enumerate(_list(raw.get("memories"))):
        if not isinstance(item, dict):
            dropped.append(f"memory[{i}]: not an object")
            continue
        kind = item.get("kind")
        content = _text(item.get("content"))
        seq = seq_ok(item.get("sourceSequence"))
        if kind not in MEMORY_KINDS:
            dropped.append(f"memory[{i}]: unknown kind {kind!r}")
            continue
        if not content or len(content) > cfg.memory_content_max_chars:
            dropped.append(f"memory[{i}]: empty or too long content")
            continue
        if seq is None:
            dropped.append(f"memory[{i}]: sourceSequence outside the range")
            continue
        if kind == "USER_FACT" and roles.get(seq) not in (None, "USER"):
            dropped.append(f"memory[{i}]: USER_FACT not from a user message")
            continue
        norm = " ".join(content.split())
        if norm in active_texts or norm in seen:
            dropped.append(f"memory[{i}]: duplicate of an existing memory")
            continue
        importance = _int(item.get("importance"))
        if importance is None:
            importance = (cfg.importance_min + cfg.importance_max) // 2
        importance = min(cfg.importance_max, max(cfg.importance_min, importance))
        supersedes: list[str] = []
        for sid in _list(item.get("supersedes")):
            if isinstance(sid, str) and sid in active_ids and sid not in supersedes:
                supersedes.append(sid)
        supersedes = supersedes[: cfg.max_supersedes]
        link = item.get("unfinishedEvent")
        ref: ExistingEventRef | NewEventRef | None = None
        if isinstance(link, dict):
            if link.get("kind") == "existing" and link.get("id") in open_ids:
                ref = ExistingEventRef(id=link["id"])
            elif link.get("kind") == "new" and _text(link.get("tempRef")) in ref_map:
                ref = NewEventRef(tempRef=ref_map[_text(link.get("tempRef"))])
        event_at = parse_local(item.get("eventAt", item.get("eventDate")), tz)
        seen.add(norm)
        memories.append(MemoryCandidate(
            tempRef="", kind=kind, content=content, importance=importance, eventAt=event_at,
            unfinishedEvent=ref, sourceSequence=seq, supersedes=supersedes,
        ))
    if len(memories) > cfg.max_memories:
        keep = sorted(range(len(memories)), key=lambda k: -memories[k].importance)[: cfg.max_memories]
        dropped.append(f"memories: kept {cfg.max_memories} of {len(memories)} by importance")
        memories = [memories[k] for k in sorted(keep)]
    # A memory may not supersede an id another kept memory already supersedes (one replacement per memory).
    taken: set[str] = set()
    for n, m in enumerate(memories, start=1):
        m.tempRef = f"m-{n}"
        m.supersedes = [s for s in m.supersedes if s not in taken]
        taken.update(m.supersedes)

    # -- relationship
    delta: RelationshipDelta | None = None
    rel = raw.get("relationshipDelta")
    if isinstance(rel, dict):
        axes = set(axes_of(inp, cfg))
        values: dict[str, int] = {}
        for axis, v in (rel.get("delta") or {}).items() if isinstance(rel.get("delta"), dict) else []:
            n = _int(v) if not isinstance(v, float) else (round(v) if math.isfinite(v) else None)
            if axis not in axes or n is None:
                dropped.append(f"relationship: unknown axis or value {axis!r}")
                continue
            n = max(-cfg.relationship_max_delta, min(cfg.relationship_max_delta, n))
            if n:
                values[axis] = n
        reason = _text(rel.get("reason"))
        seq = seq_ok(rel.get("sourceSequence"))
        if values and reason and seq is not None:
            delta = RelationshipDelta(delta=values, reason=reason, sourceSequence=seq)
        elif values:
            dropped.append("relationship: missing reason or sourceSequence")
    return CandidateBatch(memories=memories, unfinishedEvents=ops, relationshipDelta=delta), dropped


# ---------------------------------------------------------------- run


async def extract(sv: Services, inp: AnalysisInput) -> AnalysisResult:
    check_input(inp)
    cfg = sv.settings.contract
    model = sv.settings.extract_model
    if not needs_model(inp, sv.settings.tuning.memory.prefilter_min_chars):
        return AnalysisResult(candidates=CandidateBatch(), usage=to_usage(sv, "MEMORY_EXTRACTION", None, model))
    messages = fit_messages(sv, inp, inp.now or now_ms())
    params = ChatParams(model=model, temperature=0.0, max_output_tokens=MAX_OUTPUT_TOKENS)
    token = sv.breaker.before_call()
    try:
        raw, usage = await sv.provider.complete_json(
            messages, params, PROMPT, priority="background", queue_timeout=sv.settings.provider_queue_timeout_seconds,
            total_timeout=sv.settings.contract.json_total_timeout_seconds,
        )
    except (AiError, ProviderError, TimeoutError) as exc:
        err = from_provider(exc)
        sv.breaker.record(err, token)
        raise err from exc
    except BaseException:
        sv.breaker.release(token)
        raise
    sv.breaker.record(None, token)
    if not isinstance(raw, dict):
        raise AiProviderError("extraction answer is not a JSON object")
    batch, dropped = sanitize(raw, inp, cfg)
    if dropped:
        log.info("analysis %s/%s dropped %d item(s): %s", inp.scope.chatRoomId, inp.source.sourceRange.toSequence,
                 len(dropped), "; ".join(dropped[:10]))
    return AnalysisResult(candidates=batch, usage=to_usage(sv, "MEMORY_EXTRACTION", usage, model))
