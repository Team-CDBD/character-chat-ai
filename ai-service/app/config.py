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
    # Reply deadlines (seconds), both counted from the moment a model slot is held (the slot wait is
    # AI_PROVIDER_QUEUE_TIMEOUT_SECONDS on top). The BE may cancel earlier with its own deadline.
    reply_first_token_timeout_seconds: float = 30.0
    reply_total_timeout_seconds: float = 120.0
    # Memory analysis / summary: slot wait + model time together, counted from the request. Keep it below the
    # BE's own deadline for these calls (TS adapter requestTimeoutMs, default 60 000 ms) so the AI answers with
    # AiTimeoutError before the BE gives up and the model is not left working for nobody.
    json_total_timeout_seconds: float = 55.0
    # Circuit breaker around the model provider: after N consecutive provider failures, fail fast for M seconds.
    breaker_failure_threshold: int = 5
    breaker_open_seconds: float = 30.0


# Shown outside the character's voice (a banner / card next to the bubble, never inside it), so it is neutral 존댓말.
# 109: 자살예방상담전화 (통합 번호, 2024-01 개통, 2026-12 기준 운영 확인). 1577-0199: 정신건강위기상담전화.
# 1388: 청소년상담전화. 문구와 번호는 제품·법무 확인 필요.
DEFAULT_CRISIS_MESSAGE = (
    "혼자 견디지 마세요. 자살예방상담전화 109(24시간), 정신건강위기상담전화 1577-0199, 청소년상담전화 1388에서 "
    "언제든 이야기를 들어 줍니다. 위급하면 112나 119에 바로 연락하세요."
)
# Sent in place of an answer the output rules stopped (after any sentences already streamed). Neutral 반말 that
# fits most characters; the product owner may change it (AI_SAFETY__BLOCKED_REPLY_FALLBACK).
DEFAULT_BLOCKED_REPLY_FALLBACK = "…그 얘기는 하지 않을래. 다른 얘기 하자."

# Built-in rule ids of app/knowledge/safety.py; SafetyPolicy.disabled_rules may name any of them.
KNOWN_SAFETY_RULES = frozenset({
    "minor_sexual",  # input + output: a minor together with sexual content
    "minor_character_sexual",  # input: a sexual message while the character / user / recent messages are a minor
    "minor_character_explicit",  # output: sexual act wording while the character is a minor
    "explicit_sexual",  # output: explicit wording (off when allow_explicit_sexual)
    "dangerous_howto",  # input + output: weapon / drug instructions
    "self_harm_method",  # input: asking how to die (blocked, with the crisis notice); output: lethal dose amounts
    "crisis",  # input: self-harm / suicide signals → care instruction + safety.crisis
    "abuse_disclosure",  # input: a user telling of sexual abuse → care instruction + safety.abuse
    "minor_recent_context",  # input: a minor declared in recentMessages ("나 15살", "그녀는 열다섯 살")
})


def _check_regex(pattern: str) -> str:
    try:
        re.compile(pattern)
    except re.error as exc:
        raise ValueError(f"invalid regex {pattern!r}: {exc}") from exc
    return pattern


class ExtraSafetyRule(BaseModel):
    """A custom rule: hits when **every** regex in ``all_of`` matches (case-insensitive) the text, so two-signal
    rules ("A together with B") need no lookahead tricks. ``action``: ``block`` (input → AiContentBlockedError,
    output → the answer ends with the fallback), ``crisis`` (input only: the crisis care response), ``flag``
    (only logged). ``scope``: which texts it runs on."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1, max_length=64)
    all_of: list[str] = Field(min_length=1)
    action: Literal["block", "crisis", "flag"] = "block"
    scope: Literal["input", "output", "both"] = "both"

    @field_validator("all_of")
    @classmethod
    def _compiles(cls, v: list[str]) -> list[str]:
        return [_check_regex(p) for p in v]

    @model_validator(mode="after")
    def _crisis_is_input_only(self):
        if self.action == "crisis" and self.scope != "input":
            raise ValueError(f"extra rule {self.id!r}: action 'crisis' needs scope 'input'")
        return self


class SafetyPolicy(BaseModel):
    """Content safety for the v2 reply path (app/knowledge/safety.py, prompts/safety-terms.v1.json,
    prompts/chat-v2.policy.txt). Conservative defaults; the product owner decides the final scope
    (docs/be-contract-v2.md 안전 정책, 제품 확인 필요).
    Env: ``AI_SAFETY__<FIELD>``; lists as JSON, e.g. ``AI_SAFETY__DISABLED_RULES='["dangerous_howto"]'``."""

    model_config = ConfigDict(extra="forbid")

    # Rule-based input/output checks. The safety rules in the prompt stay on either way. Do not turn off in prod.
    enabled: bool = True
    # Explicit sexual content between adults. Content involving minors is always refused, whatever this says.
    allow_explicit_sexual: bool = False
    # Sent as ``safety.message`` (done line, error line, 422 body) when the user's message carries self-harm /
    # suicide or abuse signals. Never part of the character's text. Empty: ``safety`` still says crisis, no text.
    crisis_message: str = DEFAULT_CRISIS_MESSAGE
    # What happens to the reply when the user's message carries crisis / abuse signals (제품 결정 2026-12-11):
    # "block" (default): the model is not called; the call ends with AiContentBlockedError (422) whose ``safety``
    #   carries the crisis message, so the BE shows only the help guidance and no character answer.
    # "reply": the model answers in character with the care instruction, and done.safety carries the message.
    crisis_action: Literal["block", "reply"] = "block"
    # Text that ends an answer the output rules stopped (see DEFAULT_BLOCKED_REPLY_FALLBACK).
    blocked_reply_fallback: str = DEFAULT_BLOCKED_REPLY_FALLBACK
    # Term lists (JSON). Empty: the packaged prompts/safety-terms.v1.json.
    terms_file: str | None = None
    # Built-in rule ids to turn off (KNOWN_SAFETY_RULES).
    disabled_rules: list[str] = Field(default_factory=list)
    # Custom rules (ExtraSafetyRule), on top of the built-in ones.
    extra_rules: list[ExtraSafetyRule] = Field(default_factory=list)
    # Older single-regex settings, kept working: each pattern becomes an extra rule with id "custom" (block, scope
    # input / output) or "custom_crisis" (crisis, input). New settings should use extra_rules.
    blocked_input_patterns: list[str] = Field(default_factory=list)
    blocked_output_patterns: list[str] = Field(default_factory=list)
    crisis_patterns: list[str] = Field(default_factory=list)

    @field_validator("blocked_input_patterns", "blocked_output_patterns", "crisis_patterns")
    @classmethod
    def _compiles(cls, v: list[str]) -> list[str]:
        return [_check_regex(p) for p in v]

    @field_validator("disabled_rules")
    @classmethod
    def _known(cls, v: list[str]) -> list[str]:
        unknown = sorted(set(v) - KNOWN_SAFETY_RULES)
        if unknown:
            raise ValueError(f"unknown safety rule id(s) {unknown}; known: {sorted(KNOWN_SAFETY_RULES)}")
        return v

    def rule_on(self, rule_id: str) -> bool:
        return self.enabled and rule_id not in self.disabled_rules

    def all_extra_rules(self) -> list[ExtraSafetyRule]:
        legacy = (
            [ExtraSafetyRule(id="custom", all_of=[p], action="block", scope="input") for p in self.blocked_input_patterns]
            + [ExtraSafetyRule(id="custom", all_of=[p], action="block", scope="output")
               for p in self.blocked_output_patterns]
            + [ExtraSafetyRule(id="custom_crisis", all_of=[p], action="crisis", scope="input")
               for p in self.crisis_patterns]
        )
        return [*self.extra_rules, *legacy]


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
    # with AiTimeoutError without touching the circuit breaker. Reply deadlines (first token, total) start once
    # the slot is held. Must be below AI_CONTRACT__REPLY_TOTAL_TIMEOUT_SECONDS and
    # AI_CONTRACT__JSON_TOTAL_TIMEOUT_SECONDS (validated at startup).
    provider_queue_timeout_seconds: float = 30.0
    # Background calls (memory analysis, summaries, v1 memory jobs) that have waited this long for a slot are
    # served before newer replies, so a steady stream of replies cannot starve them. 0 = strict reply priority.
    provider_background_aging_seconds: float = 10.0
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

    @model_validator(mode="after")
    def deadlines_fit(self):
        """The slot wait must leave time for the model inside the BE-facing deadlines."""
        q, c = self.provider_queue_timeout_seconds, self.contract
        if q >= c.reply_total_timeout_seconds or q >= c.json_total_timeout_seconds:
            raise ValueError(
                f"AI_PROVIDER_QUEUE_TIMEOUT_SECONDS ({q:g}) must be below AI_CONTRACT__REPLY_TOTAL_TIMEOUT_SECONDS "
                f"({c.reply_total_timeout_seconds:g}) and AI_CONTRACT__JSON_TOTAL_TIMEOUT_SECONDS "
                f"({c.json_total_timeout_seconds:g})"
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
