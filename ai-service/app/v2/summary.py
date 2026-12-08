"""Summarizer (api-ai.md §4, 미정 → proposal implemented as written).

``coveredToSequence`` is the last message actually folded into the summary. When the messages do not fit the input
budget, the oldest ones that fit are summarized and the BE sends the rest next time. When not even the first
message fits next to ``previousSummary``, the call fails with ``AiInvalidInputError`` (nothing to fold).
"""

from __future__ import annotations

from app.knowledge.prompts import load
from app.providers.base import ChatParams, PromptMessage, ProviderError
from app.services import Services
from app.v2.common import json_input_budget, to_usage
from app.v2.errors import AiError, AiInvalidInputError, AiProviderError, from_provider
from app.v2.schemas import SummarizeInput, SummarizeResult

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


def _max_output(sv: Services) -> int:
    return sv.settings.tuning.context.budgets["summary"]


async def summarize(sv: Services, inp: SummarizeInput) -> SummarizeResult:
    if len({m.sequence for m in inp.messages}) != len(inp.messages):
        raise AiInvalidInputError("duplicate message sequence")
    model = sv.settings.extract_model
    messages, covered = build_messages(sv, inp)
    params = ChatParams(model=model, temperature=0.2, max_output_tokens=_max_output(sv))
    sv.breaker.before_call()
    try:
        raw, usage = await sv.provider.complete_json(
            messages, params, PROMPT, priority="background", queue_timeout=sv.settings.provider_queue_timeout_seconds
        )
    except (AiError, ProviderError, TimeoutError) as exc:
        err = from_provider(exc)
        sv.breaker.record(err)
        raise err from exc
    except BaseException:
        sv.breaker.release()
        raise
    sv.breaker.record(None)
    summary = raw.get("summary") if isinstance(raw, dict) else None
    if not isinstance(summary, str) or not summary.strip():
        raise AiProviderError("summary answer has no summary text")
    return SummarizeResult(summary=summary.strip(), coveredToSequence=covered,
                           usage=to_usage(sv, "SUMMARY", usage, model))
