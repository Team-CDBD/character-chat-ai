"""Service settings. Every value can be overridden by an environment variable prefixed with ``AI_``."""

import json
import re
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.tuning import Tuning, deep_merge

DEV_TOKEN = "local-dev-token"
LOCAL_ENVS = frozenset({"local", "test"})
MIN_TOKEN_CHARS = 24


class ContractPolicy(BaseModel):
    """Policy values of the BE contract v2 (docs/be-contract-v2.md). The BE validates candidates against its own
    deployment policy; these copies let the AI drop items the BE would reject, so one bad item never throws away the
    whole batch. Keep them equal to (or stricter than) the BE values. Env: ``AI_CONTRACT__<FIELD>``."""

    model_config = ConfigDict(extra="forbid")

    # Memory candidates (api-ai.md §3)
    importance_min: int = 1
    importance_max: int = 5
    memory_content_max_chars: int = 200
    event_content_max_chars: int = 200
    max_memories: int = 5
    max_event_operations: int = 5
    max_supersedes: int = 3
    # Relationship axes used when the BE sends no current values (ADR-0005 proposal) and the per-axis delta cap.
    relationship_axes: list[str] = Field(default_factory=lambda: ["trust", "closeness", "tension"])
    relationship_max_delta: int = 3
    # Time zone used to turn "다음 주 금요일" into epoch ms when the model answers with a local date.
    timezone: str = "Asia/Seoul"
    # Reply deadlines (seconds). The BE may cancel earlier with its own deadline.
    reply_first_token_timeout_seconds: float = 30.0
    reply_total_timeout_seconds: float = 120.0
    # Circuit breaker around the model provider: after N consecutive provider failures, fail fast for M seconds.
    breaker_failure_threshold: int = 5
    breaker_open_seconds: float = 30.0


# Shown outside the character's voice, so it is neutral 존댓말. 109: 자살예방상담전화 (통합 번호, 2024-01 개통).
DEFAULT_CRISIS_MESSAGE = (
    "(도움이 필요하다면) 혼자 견디지 마세요. 자살예방상담전화 109(24시간), 청소년상담전화 1388에서 "
    "언제든 이야기를 들어 줍니다. 위급하면 112나 119에 바로 연락하세요."
)


class SafetyPolicy(BaseModel):
    """Content safety for the v2 reply path (app/v2/safety.py, prompts/chat-v2.policy.txt). Conservative defaults;
    the product owner decides the final scope (docs/be-contract-v2.md 안전 정책, 제품 확인 필요).
    Env: ``AI_SAFETY__<FIELD>``; lists as JSON, e.g. ``AI_SAFETY__BLOCKED_INPUT_PATTERNS='["금칙어"]'``."""

    model_config = ConfigDict(extra="forbid")

    # Rule-based input/output checks. The safety rules in the prompt stay on either way. Do not turn off in prod.
    enabled: bool = True
    # Explicit sexual content between adults. Content involving minors is always refused, whatever this says.
    allow_explicit_sexual: bool = False
    # Appended (as its own delta) to a reply when the user's message carries self-harm / suicide signals.
    # Empty: the character still answers with care (prompt), but no fixed text is added.
    crisis_message: str = DEFAULT_CRISIS_MESSAGE
    # Extra regexes (case-insensitive), on top of the built-in rules. Input: latestUserMessage and the character
    # settings → AiContentBlockedError before the model runs. Output: a matching answer chunk stops the stream.
    blocked_input_patterns: list[str] = Field(default_factory=list)
    blocked_output_patterns: list[str] = Field(default_factory=list)
    crisis_patterns: list[str] = Field(default_factory=list)

    @field_validator("blocked_input_patterns", "blocked_output_patterns", "crisis_patterns")
    @classmethod
    def _compiles(cls, v: list[str]) -> list[str]:
        for pattern in v:
            try:
                re.compile(pattern)
            except re.error as exc:
                raise ValueError(f"invalid regex {pattern!r}: {exc}") from exc
        return v


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="AI_", env_file=".env", extra="ignore", env_nested_delimiter="__",
                                      env_ignore_empty=True)

    env: str = "local"
    database_url: str = "postgresql+asyncpg://ai:ai@localhost:5432/ai"

    # Service-to-service auth: BE sends ``Authorization: Bearer <token>``.
    # Outside AI_ENV=local/test the dev token is refused at startup (no_dev_token_outside_local).
    service_tokens: list[str] = Field(default_factory=lambda: [DEV_TOKEN])

    provider: Literal["ollama", "openai", "mock"] = "ollama"
    ollama_base_url: str = "http://localhost:11434"
    openai_api_key: SecretStr | None = None
    provider_timeout_seconds: float = 120.0
    # Model calls at once per API/worker process. Ollama: keep at or below the server's OLLAMA_NUM_PARALLEL.
    provider_max_concurrency: int = 1
    # v2 calls wait at most this long for a model slot (replies before memory analysis / summaries), then fail
    # with AiTimeoutError without touching the circuit breaker. Reply deadlines start once the slot is held.
    provider_queue_timeout_seconds: float = 30.0
    chat_model: str = "gemma4:12b"
    extract_model: str = "gemma4:12b"
    embedding_model: str = "embeddinggemma"
    ollama_num_ctx: int = 8192

    # Token counting (providers/tokens.py). Exact when a tokenizer is available, otherwise an estimate
    # calibrated from the token counts the provider reports.
    tokenizer_file: str | None = None  # Hugging Face tokenizer.json for the chat model (e.g. Gemma)
    token_calibration: bool = True

    @model_validator(mode="after")
    def no_dev_token_outside_local(self):
        """Outside local/test, refuse to start with the repo's dev token, an empty list or short tokens."""
        if self.env not in LOCAL_ENVS:
            bad = [t for t in self.service_tokens if t == DEV_TOKEN or len(t.strip()) < MIN_TOKEN_CHARS]
            if not self.service_tokens or bad:
                raise ValueError(
                    f"AI_ENV={self.env}: set AI_SERVICE_TOKENS to secret tokens of at least {MIN_TOKEN_CHARS} "
                    f"characters (the dev token '{DEV_TOKEN}' is only allowed when AI_ENV is one of {sorted(LOCAL_ENVS)})"
                )
        return self

    @model_validator(mode="before")
    @classmethod
    def provider_defaults(cls, values):
        profiles = {
            "openai": ("gpt-4o-mini", "gpt-4o-mini", "text-embedding-3-small"),
            "mock": ("mock-chat", "mock-extract", "mock-embed"),
        }
        values = dict(values)
        file = values.get("tuning_file")
        if file:
            from_file = json.loads(Path(file).read_text(encoding="utf-8"))
            env_tuning = values.get("tuning") or {}
            if isinstance(env_tuning, Tuning):
                env_tuning = env_tuning.model_dump(exclude_unset=True)
            if isinstance(env_tuning, str):
                env_tuning = json.loads(env_tuning)
            if isinstance(env_tuning, dict):
                values["tuning"] = deep_merge(from_file, env_tuning)
        if values.get("provider") in profiles:
            for key, value in zip(
                ("chat_model", "extract_model", "embedding_model"), profiles[values["provider"]], strict=True
            ):
                values.setdefault(key, value)
            values.setdefault("provider_max_concurrency", 8)
            values.setdefault("provider_timeout_seconds", 30.0)
        else:
            values.setdefault("generation_slots", 1)
            values.setdefault("memory_slots", 1)
            values.setdefault("lease_seconds", 600.0)
        return values

    # Worker slots (plan §12: generation 8, memory 4)
    generation_slots: int = 8
    memory_slots: int = 4
    lifecycle_batch: int = 50
    poll_interval_seconds: float = 0.2
    lease_seconds: float = 30.0

    # Dialogue / context (plan §04, §06)
    recent_window_turns: int = 6
    min_recent_window_turns: int = 3
    memory_wait_max_seconds: float = 3.0
    context_wait_default_seconds: float = 10.0
    snapshot_ttl_hours: int = 24
    summary_every_turns: int = 6
    retrieval_top_k: int = 8
    retrieval_gate: float = 0.25
    unfinished_gate: float = 0.30
    regenerate_temperature_bump: float = 0.1

    # Embedding re-index sweep (worker): re-embeds memories whose embedding is missing, failed or was
    # made by a different AI_EMBEDDING_MODEL. 0 disables the sweep (memory jobs still retry their own).
    reindex_interval_seconds: float = 60.0
    reindex_sweep_batch: int = 32
    # Failed revision checks (model down) are re-queued after this long; until then the conversation's
    # unchecked character facts stay hidden.
    revision_retry_after_seconds: float = 300.0

    # Retention (plan §11, 24h): expired context snapshots are deleted, and finished generations older than
    # this lose their SSE bodies and request copy (the final result stays queryable). 0 disables the sweep.
    retention_hours: float = 24.0
    retention_sweep_batch: int = 500

    # Lifecycle events whose apply raised are retried with exponential backoff (base * 2^n, capped);
    # after max attempts they wait for BE to re-send the same eventId.
    lifecycle_retry_base_seconds: float = 5.0
    lifecycle_retry_max_seconds: float = 600.0
    lifecycle_max_attempts: int = 10

    # Data-decided tuning values with defaults (app/tuning.py, docs/tuning.md)
    tuning_file: str | None = None
    tuning: Tuning = Field(default_factory=Tuning)

    # BE contract v2 (/internal/ai/v2): stateless reply / analysis / summary calls
    contract: ContractPolicy = Field(default_factory=ContractPolicy)
    safety: SafetyPolicy = Field(default_factory=SafetyPolicy)

    # SSE
    sse_poll_interval_seconds: float = 0.1
    sse_keepalive_seconds: float = 15.0


@lru_cache
def get_settings() -> Settings:
    return Settings()


class _EnvOnly(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="AI_", env_file=".env", extra="ignore", env_ignore_empty=True)
    env: str = "local"


def deploy_env() -> str:
    """``AI_ENV`` alone, without validating the rest of the settings (used while building the app)."""
    return _EnvOnly().env
