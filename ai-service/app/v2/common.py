"""Helpers shared by the v2 calls: time conversion and usage."""

from __future__ import annotations

import re
import time
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from app.providers.base import Usage as ProviderUsage
from app.services import Services
from app.v2.schemas import Usage, UsagePurpose

_WEEKDAYS = "월화수목금토일"
_DATE = re.compile(r"^\s*(\d{4})-(\d{2})-(\d{2})(?:[T ](\d{2}):(\d{2})(?::(\d{2}))?)?\s*$")


def now_ms() -> int:
    return int(time.time() * 1000)


def format_local(ms: int, tz: str, *, with_time: bool = True) -> str:
    """``2026-12-07(월) 20:50`` in the policy time zone. Prompts see local dates, never epoch numbers."""
    dt = datetime.fromtimestamp(ms / 1000, tz=UTC).astimezone(ZoneInfo(tz))
    text = f"{dt:%Y-%m-%d}({_WEEKDAYS[dt.weekday()]})"
    return f"{text} {dt:%H:%M}" if with_time else text


def parse_local(value: object, tz: str) -> int | None:
    """Model output → epoch ms. Accepts ``YYYY-MM-DD`` (local midnight), ``YYYY-MM-DDTHH:MM[:SS]`` (local),
    an ISO string with an offset, or an epoch-ms integer. Anything else is ``None`` (unknown time)."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        return int(value) if value > 10**11 else None  # epoch seconds or junk numbers are not trusted
    if not isinstance(value, str) or not value.strip():
        return None
    m = _DATE.match(value)
    try:
        if m:
            y, mo, d, h, mi, s = (int(g) if g else 0 for g in m.groups())
            dt = datetime(y, mo, d, h, mi, s, tzinfo=ZoneInfo(tz))
        else:
            dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=ZoneInfo(tz))
    except ValueError:
        return None
    return int(dt.timestamp() * 1000)


def json_input_budget(sv: Services, max_output_tokens: int) -> int:
    """Input tokens for a JSON call (analysis, summary): the reply's input + output total, minus this call's
    output, so every call fits the same model context (AI_OLLAMA_NUM_CTX)."""
    ctx = sv.settings.tuning.context
    return min(ctx.input_budget, ctx.input_budget + ctx.output_tokens - max_output_tokens)


def to_usage(sv: Services, purpose: UsagePurpose, usage: ProviderUsage | None, model: str) -> Usage:
    return Usage(
        purpose=purpose,
        provider=sv.provider.provider.name,
        model=(usage.model if usage and usage.model else model),
        inputTokens=usage.input_tokens if usage else 0,
        outputTokens=usage.output_tokens if usage else 0,
        cachedInputTokens=usage.cached_input_tokens if usage else 0,
    )
