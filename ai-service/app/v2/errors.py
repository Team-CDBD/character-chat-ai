"""Error names of api-ai.md §6 and the provider circuit breaker (domain.md 6절: 타임아웃·서킷브레이커는 AI 담당).

``AbortError`` is never produced here: the BE aborts by closing the connection, and its own HTTP client raises
``AbortError`` (the TS adapter keeps that name).
"""

from __future__ import annotations

import time

from app.providers.base import ProviderContentBlocked, ProviderError, ProviderTimeout

HTTP_STATUS = {
    "AiInvalidInputError": 422,
    "AiUnauthorizedError": 401,
    "AiTimeoutError": 504,
    "AiProviderError": 502,
    "AiContentBlockedError": 422,
}


class AiError(Exception):
    name = "AiProviderError"

    def __init__(self, message: str = "") -> None:
        super().__init__(message)
        self.message = message

    @property
    def status(self) -> int:
        return HTTP_STATUS[self.name]


class AiTimeoutError(AiError):
    name = "AiTimeoutError"


class AiProviderError(AiError):
    name = "AiProviderError"


class AiContentBlockedError(AiError):
    name = "AiContentBlockedError"


class AiInvalidInputError(AiError):
    name = "AiInvalidInputError"


def from_provider(exc: BaseException) -> AiError:
    """Map provider-layer exceptions to the contract names. Anything unknown is a provider error."""
    if isinstance(exc, AiError):
        return exc
    if isinstance(exc, ProviderContentBlocked):
        return AiContentBlockedError(str(exc))
    if isinstance(exc, ProviderTimeout | TimeoutError):
        return AiTimeoutError(str(exc) or "model call timed out")
    if isinstance(exc, ProviderError):
        return AiProviderError(str(exc))
    return AiProviderError(f"{type(exc).__name__}: {exc}")


class CircuitBreaker:
    """Consecutive-failure breaker. Open: calls fail fast with ``AiProviderError`` until ``open_seconds`` pass;
    then one call is let through (half-open) and its result closes or re-opens the breaker.

    Only provider failures count (timeouts, 5xx, malformed output). Content blocks, invalid input and BE aborts
    say nothing about the provider's health.
    """

    def __init__(self, failure_threshold: int, open_seconds: float, clock=time.monotonic) -> None:
        self.threshold = max(1, failure_threshold)
        self.open_seconds = open_seconds
        self.clock = clock
        self.failures = 0
        self.opened_at: float | None = None

    @property
    def state(self) -> str:
        if self.opened_at is None:
            return "closed"
        return "half-open" if self.clock() - self.opened_at >= self.open_seconds else "open"

    def before_call(self) -> None:
        if self.state == "open":
            raise AiProviderError("model provider circuit is open after repeated failures")

    def record(self, exc: BaseException | None) -> None:
        if exc is None:
            self.failures, self.opened_at = 0, None
            return
        err = from_provider(exc)
        if not isinstance(err, AiTimeoutError | AiProviderError):
            return
        self.failures += 1
        if self.failures >= self.threshold or self.state == "half-open":
            self.opened_at = self.clock()
