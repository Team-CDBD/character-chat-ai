from __future__ import annotations

from dataclasses import dataclass, field

from app.config import Settings, get_settings
from app.persistence.db import Database
from app.providers.base import ModelProvider, ProviderAdapter
from app.providers.registry import build_adapter
from app.v2.errors import CircuitBreaker


@dataclass
class Services:
    settings: Settings
    db: Database
    provider: ProviderAdapter
    breaker: CircuitBreaker = field(init=False)

    def __post_init__(self) -> None:
        c = self.settings.contract
        # A half-open trial may queue for a slot and then run a whole reply before it reports back.
        trial = self.settings.provider_queue_timeout_seconds + max(c.reply_total_timeout_seconds,
                                                                   c.json_total_timeout_seconds)
        self.breaker = CircuitBreaker(c.breaker_failure_threshold, c.breaker_open_seconds, trial_seconds=trial)

    @classmethod
    def create(cls, settings: Settings | None = None, provider: ModelProvider | None = None) -> Services:
        settings = settings or get_settings()
        return cls(settings=settings, db=Database(settings.database_url), provider=build_adapter(settings, provider))
