"""Summarizer (api-ai.md §4, 미정 → proposal implemented as written).

``coveredToSequence`` is the last message actually folded into the summary. When the messages do not fit the input
budget, the oldest ones that fit are summarized and the BE sends the rest next time. When not even the first
message fits next to ``previousSummary``, the call fails with ``AiInvalidInputError`` (nothing to fold).
"""

from __future__ import annotations

import logging
import re

from app.knowledge.prompts import load
from app.providers.base import ChatParams, PromptMessage, ProviderError
from app.services import Services
from app.v2.common import json_input_budget, to_usage
from app.v2.errors import AiError, AiInvalidInputError, AiProviderError, from_provider
from app.v2.schemas import MAX_SUMMARY, SummarizeInput, SummarizeResult

log = logging.getLogger(__name__)
PROMPT = "summary-v2"
SPEAKER = {"USER": "사용자", "CHARACTER": "캐릭터", "SCENE": "장면"}


def build_messages(sv: Services, inp: SummarizeInput) -> tuple[list[PromptMessage], int]:
    count = sv.provider.count_tokens
    budget = json_input_budget(sv, _max_output(sv))
    system = load(PROMPT)
    previous = (inp.previousSummary or "").strip()
    head = f"<previous_summary>\n{previous or '(없음)'}\n</previous_summary>\n<messages>"
    used = count(system) + count(head) + 20
    lines: list[str] = []
    covered: int | None = None
    for m in sorted(inp.messages, key=lambda x: x.sequence):
        line = f"[{m.sequence}] {SPEAKER[m.role]}: {m.content}"
        cost = count(line) + 1
        if used + cost > budget:
            if not lines:
                raise AiInvalidInputError(
                    f"previousSummary and message {m.sequence} do not fit the {budget}-token summary budget"
                )
            break
        lines.append(line)
        used += cost
        covered = m.sequence
    assert covered is not None
    user = "\n".join([head, *lines, "</messages>"])
    return [PromptMessage("system", system), PromptMessage("user", user)], covered


_SENTENCE_END = re.compile(r"[.!?。…]+[\"'”’)]?\s+|\n+")


def cap_summary(text: str, limit: int = MAX_SUMMARY) -> str:
    """Keep the summary within the length the BE may send back as ``previousSummary``. Over it, the oldest part
    goes first (the same end the reply prompt trims), cut at a sentence boundary (else a space)."""
    if len(text) <= limit:
        return text
    tail = text[len(text) - limit:]
    m = _SENTENCE_END.search(tail)
    if m is not None and m.end() < len(tail):
        return tail[m.end():].strip()
    space = tail.find(" ")
    return (tail[space + 1:] if 0 <= space < len(tail) - 1 else tail).strip()


def _max_output(sv: Services) -> int:
    return sv.settings.tuning.context.budgets["summary"]


async def summarize(sv: Services, inp: SummarizeInput) -> SummarizeResult:
    if len({m.sequence for m in inp.messages}) != len(inp.messages):
        raise AiInvalidInputError("duplicate message sequence")
    model = sv.settings.extract_model
    messages, covered = build_messages(sv, inp)
    params = ChatParams(model=model, temperature=0.2, max_output_tokens=_max_output(sv))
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
    summary = raw.get("summary") if isinstance(raw, dict) else None
    if not isinstance(summary, str) or not summary.strip():
        raise AiProviderError("summary answer has no summary text")
    capped = cap_summary(summary.strip())
    if len(capped) < len(summary.strip()):
        log.info("summary %s: answer of %d chars cut to %d (MAX_SUMMARY)", inp.scope.chatRoomId, len(summary.strip()),
                 len(capped))
    return SummarizeResult(summary=capped, coveredToSequence=covered,
                           usage=to_usage(sv, "SUMMARY", usage, model))
