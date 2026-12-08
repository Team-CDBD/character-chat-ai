"""Provider Adapter (plan §05, §12).

All model calls go through :class:`ProviderAdapter`. It normalizes errors, timeouts and
usage so provider differences never leak into the rest of the service, and it owns the
concurrency slot. A concrete provider only implements :class:`ModelProvider`.
"""

from __future__ import annotations

import asyncio
import math
import time
from collections import deque
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

from app.providers.tokens import TokenCounter, estimate_tokens

Role = Literal["system", "user", "assistant"]
# Who waits for a model slot. A user is watching a reply; memory analysis, summaries and embeddings can wait.
Priority = Literal["reply", "background"]


@dataclass(frozen=True)
class PromptMessage:
    role: Role
    content: str


@dataclass
class Usage:
    model: str
    input_tokens: int = 0
    output_tokens: int = 0
    cached_input_tokens: int = 0  # prompt tokens served from the provider's cache (0 when not reported)

    def as_dict(self) -> dict[str, Any]:
        return {"model": self.model, "inputTokens": self.input_tokens, "outputTokens": self.output_tokens}


@dataclass
class ChatParams:
    model: str
    temperature: float = 0.8
    max_output_tokens: int = 600
    metadata: dict[str, Any] = field(default_factory=dict)
    # Streaming chat only: a stop at the output-token limit ends the stream normally (``Truncated`` is yielded)
    # instead of raising. JSON calls always treat it as an error: half an object is useless.
    allow_truncation: bool = False


@dataclass(frozen=True)
class Truncated:
    """Yielded by ``stream_chat`` (before usage) when ``allow_truncation`` is set and the model hit its limit."""

    reason: str = "length"


class ProviderError(Exception):
    """Non-timeout provider failure (rate limit, 5xx, malformed output)."""


class ProviderTimeout(ProviderError):
    pass


class ProviderBusy(ProviderTimeout):
    """No model slot came free within the queue timeout. The model was never called, so this says nothing about
    the provider's health (the circuit breaker ignores it). A timeout subclass so v1 callers keep their mapping."""


class ProviderContentBlocked(ProviderError):
    """The provider refused the request or stopped the output under its safety policy."""


# ``estimate_tokens`` (re-exported) is the fixed conservative estimate; the adapter prefers an exact or
# calibrated counter (providers/tokens.py).
__all__ = ["estimate_tokens"]


class ModelProvider(Protocol):
    name: str

    def stream_chat(
        self, messages: list[PromptMessage], params: ChatParams
    ) -> AsyncIterator[str | Usage | Truncated]:
        """Yield text deltas. Must raise ProviderError / ProviderTimeout on failure."""
        ...

    async def complete_json(
        self, messages: list[PromptMessage], params: ChatParams, schema_name: str
    ) -> tuple[dict[str, Any], Usage]: ...

    async def embed(self, texts: list[str], model: str) -> tuple[list[list[float]], Usage]: ...

    def count_tokens(self, text: str) -> int: ...


@dataclass
class StreamOutcome:
    text: str
    usage: Usage
    truncated: bool = False  # the model stopped at max_output_tokens (only with ChatParams.allow_truncation)


class PrioritySlots:
    """Counting semaphore with two FIFO queues: a freed slot goes to a waiting reply before any background call,
    and a background call never jumps ahead of a waiting reply. ``acquire`` takes an optional wait limit.

    Aging: a background waiter that has waited ``background_aging`` seconds or more is served before replies, so a
    steady stream of replies cannot starve memory analysis, summaries or v1 memory jobs (those wait without a
    limit). ``0`` turns aging off (strict reply priority).

    A slot is handed straight to the next waiter on release, so a free slot and a waiter never coexist.
    """

    def __init__(self, size: int, *, background_aging: float = 0.0, clock=time.monotonic) -> None:
        self.size = max(1, size)
        self.active = 0
        self.background_aging = background_aging
        self.clock = clock
        # (future, enqueue time) per priority
        self._queues: dict[Priority, deque[tuple[asyncio.Future[None], float]]] = {
            "reply": deque(), "background": deque()}

    @property
    def available(self) -> int:
        return self.size - self.active

    def locked(self) -> bool:
        return self.active >= self.size

    def waiting(self, priority: Priority | None = None) -> int:
        queues = [self._queues[priority]] if priority else list(self._queues.values())
        return sum(1 for q in queues for f, _ in q if not f.done())

    def _aged_background(self) -> int:
        if self.background_aging <= 0:
            return 0
        now = self.clock()
        return sum(1 for f, t in self._queues["background"] if not f.done() and now - t >= self.background_aging)

    async def acquire(self, priority: Priority = "reply", timeout: float | None = None) -> None:
        """Take a slot; ``TimeoutError`` after ``timeout`` seconds in the queue (``None`` waits forever)."""
        if priority == "background":
            ahead = self.waiting()
        else:
            ahead = self.waiting("reply") + self._aged_background()
        if self.active < self.size and not ahead:
            self.active += 1
            return
        fut: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        queue = self._queues[priority]
        entry = (fut, self.clock())
        queue.append(entry)
        try:
            await asyncio.wait_for(fut, timeout)
        except BaseException:  # timeout or cancel: give back a slot that was handed over at the same moment
            if fut.done() and not fut.cancelled():
                self.release()
            elif entry in queue:
                queue.remove(entry)
            raise

    def _pop_live(self, priority: Priority) -> asyncio.Future[None] | None:
        queue = self._queues[priority]
        while queue:
            fut, _ = queue.popleft()
            if not fut.done():
                return fut
        return None

    def release(self) -> None:
        order: tuple[Priority, ...] = ("reply", "background")
        if self._aged_background():
            order = ("background", "reply")  # the oldest background waiter has waited long enough
        for priority in order:
            fut = self._pop_live(priority)
            if fut is not None:
                fut.set_result(None)  # the slot moves to this waiter; ``active`` is unchanged
                return
        self.active = max(0, self.active - 1)


class ProviderAdapter:
    def __init__(
        self,
        provider: ModelProvider,
        *,
        timeout_seconds: float,
        max_concurrency: int,
        counter: TokenCounter | None = None,
        count_model: str | None = None,
        background_aging: float = 0.0,
    ) -> None:
        self.provider = provider
        self.timeout = timeout_seconds
        self._slots = PrioritySlots(max_concurrency, background_aging=background_aging)
        self.counter = counter or TokenCounter(calibrate=False, fallback=provider.count_tokens)
        self.count_model = count_model  # calibration only learns from calls to this (the chat) model

    def count_tokens(self, text: str) -> int:
        return self.counter.count(text)

    @property
    def token_count_source(self) -> str:
        return self.counter.source

    def _observe(self, messages: list[PromptMessage], params: ChatParams, usage: Usage | None) -> None:
        if usage is not None and usage.input_tokens and (self.count_model is None or params.model == self.count_model):
            self.counter.observe([m.content for m in messages], usage.input_tokens)

    @asynccontextmanager
    async def slot(self, priority: Priority, queue_timeout: float | None) -> AsyncIterator[None]:
        """Hold one model slot. Waiting longer than ``queue_timeout`` raises :class:`ProviderBusy`."""
        try:
            await self._slots.acquire(priority, queue_timeout)
        except TimeoutError as exc:
            raise ProviderBusy(
                f"no model slot free within {queue_timeout:g}s ({self._slots.waiting()} call(s) still waiting)"
            ) from exc
        try:
            yield
        finally:
            self._slots.release()

    async def stream_chat(
        self,
        messages: list[PromptMessage],
        params: ChatParams,
        *,
        priority: Priority = "reply",
        queue_timeout: float | None = None,
        first_token_timeout: float | None = None,
        total_timeout: float | None = None,
    ) -> AsyncIterator[str | StreamOutcome]:
        """Yield deltas, then a final :class:`StreamOutcome` with normalized usage.

        Time in the slot queue (``queue_timeout``, unbounded by default; :class:`ProviderBusy` when it runs out) is
        separate from model time: ``first_token_timeout`` and ``total_timeout`` both start once the slot is held,
        so a queued request is not charged for the wait (and a queued request never fails as a provider timeout).
        ``total_timeout`` also counts the time the caller spends between deltas.
        """
        async with self.slot(priority, queue_timeout):
            loop = asyncio.get_running_loop()
            deadline = loop.time() + total_timeout if total_timeout is not None else math.inf
            parts: list[str] = []
            reported_usage = None
            truncated = False
            iterator = self.provider.stream_chat(messages, params).__aiter__()
            try:
                while True:
                    wait = self.timeout
                    if first_token_timeout is not None and not parts:
                        wait = min(wait, first_token_timeout)
                    total_left = deadline - loop.time()
                    try:
                        delta = await asyncio.wait_for(iterator.__anext__(), timeout=max(0.0, min(wait, total_left)))
                    except StopAsyncIteration:
                        break
                    except TimeoutError as exc:
                        if total_left <= wait:
                            raise ProviderTimeout("reply total deadline exceeded") from exc
                        what = "first token" if not parts else "provider stream"
                        raise ProviderTimeout(f"{what} timed out") from exc
                    except ProviderError:
                        raise
                    except Exception as exc:  # normalize unknown SDK errors
                        raise ProviderError(str(exc)) from exc
                    if isinstance(delta, Usage):
                        reported_usage = delta
                        continue
                    if isinstance(delta, Truncated):
                        truncated = True
                        continue
                    if not delta:
                        continue
                    parts.append(delta)
                    yield delta
            finally:
                # Close the provider stream (its HTTP connection) on every exit: completion, error, the attempt
                # deadline cancelling us, or the caller abandoning the stream. Ollama stops generating when the
                # client goes away, so the slot and the model are free for the next request.
                aclose = getattr(iterator, "aclose", None)
                if aclose is not None:
                    await aclose()
            text = "".join(parts)
            self._observe(messages, params, reported_usage)
            usage = reported_usage or Usage(
                model=params.model,
                input_tokens=sum(self.count_tokens(m.content) for m in messages),
                output_tokens=self.count_tokens(text),
            )
            yield StreamOutcome(text=text, usage=usage, truncated=truncated)

    async def complete_json(
        self,
        messages: list[PromptMessage],
        params: ChatParams,
        schema_name: str,
        *,
        priority: Priority = "background",
        queue_timeout: float | None = None,
        total_timeout: float | None = None,
    ) -> tuple[dict[str, Any], Usage]:
        """``total_timeout`` caps slot wait + model time together (counted from this call). Running out while
        still queued is :class:`ProviderBusy` (the model was never called); afterwards :class:`ProviderTimeout`."""
        started = time.monotonic()
        if total_timeout is not None:
            queue_timeout = total_timeout if queue_timeout is None else min(queue_timeout, total_timeout)
        async with self.slot(priority, queue_timeout):
            wait = self.timeout
            if total_timeout is not None:
                wait = min(wait, max(0.0, total_timeout - (time.monotonic() - started)))
            try:
                result, usage = await asyncio.wait_for(
                    self.provider.complete_json(messages, params, schema_name), timeout=wait
                )
            except TimeoutError as exc:
                raise ProviderTimeout(f"{schema_name} timed out") from exc
            except ProviderError:
                raise
            except Exception as exc:
                raise ProviderError(str(exc)) from exc
        self._observe(messages, params, usage)
        return result, usage

    async def embed(
        self, texts: list[str], model: str, *, priority: Priority = "background", queue_timeout: float | None = None
    ) -> tuple[list[list[float]], Usage]:
        async with self.slot(priority, queue_timeout):
            try:
                return await asyncio.wait_for(self.provider.embed(texts, model), timeout=self.timeout)
            except TimeoutError as exc:
                raise ProviderTimeout("embedding timed out") from exc
            except ProviderError:
                raise
            except Exception as exc:
                raise ProviderError(str(exc)) from exc
