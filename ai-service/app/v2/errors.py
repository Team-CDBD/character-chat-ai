"""Error names of api-ai.md §6 and the provider circuit breaker (domain.md 6절: 타임아웃·서킷브레이커는 AI 담당).

``AbortError`` is never produced here: the BE aborts by closing the connection, and its own HTTP client raises
``AbortError`` (the TS adapter keeps that name).
"""

from __future__ import annotations

import time

from app.providers.base import ProviderBusy, ProviderContentBlocked, ProviderError, ProviderTimeout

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


class AiBusyError(AiTimeoutError):
    """No model slot came free within ``AI_PROVIDER_QUEUE_TIMEOUT_SECONDS``. Sent as ``AiTimeoutError`` (the BE sees
    "did not finish in time, retry later"); kept as its own class so the circuit breaker does not count it."""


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
    if isinstance(exc, ProviderBusy):
        return AiBusyError(str(exc))
    if isinstance(exc, ProviderTimeout | TimeoutError):
        return AiTimeoutError(str(exc) or "model call timed out")
    if isinstance(exc, ProviderError):
        return AiProviderError(str(exc))
    return AiProviderError(f"{type(exc).__name__}: {exc}")


class CircuitBreaker:
    """Consecutive-failure breaker. Open: calls fail fast with ``AiProviderError`` until ``open_seconds`` pass;
    then exactly one trial call is let through (half-open) and its result closes or re-opens the breaker. Other
    calls fail fast while the trial runs. A trial whose outcome is never recorded (the caller vanished) expires
    after ``open_seconds``.

    Only provider failures count (timeouts, 5xx, malformed output). Content blocks, invalid input, BE aborts and
    queue-wait timeouts (:class:`AiBusyError`, the model was never called) say nothing about the provider's health.
    """

    def __init__(self, failure_threshold: int, open_seconds: float, clock=time.monotonic) -> None:
        self.threshold = max(1, failure_threshold)
        self.open_seconds = open_seconds
        self.clock = clock
        self.failures = 0
        self.opened_at: float | None = None
        self.trial_at: float | None = None  # when the half-open trial call was let through

    @property
    def state(self) -> str:
        if self.opened_at is None:
            return "closed"
        return "half-open" if self.clock() - self.opened_at >= self.open_seconds else "open"

    def _trial_running(self) -> bool:
        return self.trial_at is not None and self.clock() - self.trial_at < self.open_seconds

    def check(self) -> None:
        """Fail fast without taking the half-open trial (route-level pre-check)."""
        state = self.state
        if state == "open" or (state == "half-open" and self._trial_running()):
            raise AiProviderError("model provider circuit is open after repeated failures")

    def before_call(self) -> None:
        """Call right before the model call; every path after it must end in :meth:`record` or :meth:`release`."""
        self.check()
        if self.state == "half-open":
            self.trial_at = self.clock()

    def release(self) -> None:
        """The call ended without saying anything about the provider (cancelled): free the trial."""
        self.trial_at = None

    def record(self, exc: BaseException | None) -> None:
        self.trial_at = None
        if exc is None:
            self.failures, self.opened_at = 0, None
            return
        err = from_provider(exc)
        if isinstance(err, AiBusyError) or not isinstance(err, AiTimeoutError | AiProviderError):
            return
        self.failures += 1
        if self.failures >= self.threshold or self.state == "half-open":
            self.opened_at = self.clock()
