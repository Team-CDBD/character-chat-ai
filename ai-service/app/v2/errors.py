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

    def __init__(self, message: str = "", *, safety: dict[str, object] | None = None) -> None:
        super().__init__(message)
        self.message = message
        # The ``safety`` notice of the error body / error line (crisis help message), when one applies.
        self.safety = safety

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
    calls fail fast while the trial runs.

    :meth:`before_call` returns a token: the trial's token, or ``None`` for an ordinary call. Pass it back to
    :meth:`record` / :meth:`release`; only the trial's own token frees the trial slot, so an ordinary call that
    started before the breaker opened and ends during the trial cannot let a second trial through. A trial whose
    outcome is never recorded (the caller vanished) expires after ``trial_seconds`` (default ``open_seconds``;
    Services sets queue timeout + the longest call deadline, so a slow but live trial is never doubled).

    Only provider failures count (timeouts, 5xx, malformed output). Content blocks, invalid input, BE aborts and
    queue-wait timeouts (:class:`AiBusyError`, the model was never called) say nothing about the provider's health.
    """

    def __init__(
        self, failure_threshold: int, open_seconds: float, clock=time.monotonic, *, trial_seconds: float | None = None
    ) -> None:
        self.threshold = max(1, failure_threshold)
        self.open_seconds = open_seconds
        self.trial_seconds = max(open_seconds, trial_seconds or 0.0)
        self.clock = clock
        self.failures = 0
        self.opened_at: float | None = None
        self.trial_at: float | None = None  # when the half-open trial call was let through
        self._trial_token: int | None = None
        self._next_token = 0

    @property
    def state(self) -> str:
        if self.opened_at is None:
            return "closed"
        return "half-open" if self.clock() - self.opened_at >= self.open_seconds else "open"

    def _trial_running(self) -> bool:
        return self.trial_at is not None and self.clock() - self.trial_at < self.trial_seconds

    def check(self) -> None:
        """Fail fast without taking the half-open trial (route-level pre-check)."""
        state = self.state
        if state == "open" or (state == "half-open" and self._trial_running()):
            raise AiProviderError("model provider circuit is open after repeated failures")

    def before_call(self) -> int | None:
        """Call right before the model call; every path after it must end in :meth:`record` or :meth:`release`
        with the returned token."""
        self.check()
        if self.state != "half-open":
            return None
        self._next_token += 1
        self._trial_token, self.trial_at = self._next_token, self.clock()
        return self._trial_token

    def _end_trial(self, token: int | None) -> None:
        if token is not None and token == self._trial_token:
            self._trial_token, self.trial_at = None, None

    def release(self, token: int | None = None) -> None:
        """The call ended without saying anything about the provider (cancelled, blocked): free the trial."""
        self._end_trial(token)

    def record(self, exc: BaseException | None, token: int | None = None) -> None:
        self._end_trial(token)
        if exc is None:
            self.failures, self.opened_at = 0, None
            self._trial_token, self.trial_at = None, None  # closed: any trial still running is an ordinary call now
            return
        err = from_provider(exc)
        if isinstance(err, AiBusyError) or not isinstance(err, AiTimeoutError | AiProviderError):
            return
        self.failures += 1
        if self.failures >= self.threshold or self.state == "half-open":
            self.opened_at = self.clock()
