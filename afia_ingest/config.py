"""Runtime configuration from environment variables."""
from __future__ import annotations

import os
from dataclasses import dataclass, field


def _int(name: str, default: int) -> int:
    return int(os.environ.get(name, default))


def _float(name: str, default: float) -> float:
    return float(os.environ.get(name, default))


@dataclass(frozen=True)
class Settings:
    database_url: str = field(default_factory=lambda: os.environ.get(
        "DATABASE_URL", "postgresql://afia:afia@localhost:5432/afia_staging"))
    env: str = field(default_factory=lambda: os.environ.get("AFIA_ENV", "staging"))
    # Identifies us to public APIs (Open Food Facts, openFDA, etc. ask for this).
    contact: str = field(default_factory=lambda: os.environ.get(
        "AFIA_CONTACT", "Afia Marketplace ingestion (contact: https://afiaon.com)"))
    worker_concurrency: int = field(default_factory=lambda: _int("WORKER_CONCURRENCY", 4))
    lease_seconds: int = field(default_factory=lambda: _int("JOB_LEASE_SECONDS", 300))
    # Optional credentials. Adapters that need a missing one stay disabled.
    fdc_api_key: str | None = field(default_factory=lambda: os.environ.get("FDC_API_KEY"))
    openfda_api_key: str | None = field(default_factory=lambda: os.environ.get("OPENFDA_API_KEY"))
    google_books_key: str | None = field(default_factory=lambda: os.environ.get("GOOGLE_BOOKS_API_KEY"))
    anthropic_api_key: str | None = field(default_factory=lambda: os.environ.get("ANTHROPIC_API_KEY"))
    ai_model: str = field(default_factory=lambda: os.environ.get("AI_MODEL", "claude-haiku-5-5"))
    ai_daily_budget_usd: float = field(default_factory=lambda: _float("AI_DAILY_BUDGET_USD", 5.0))
    # Allow fixture loading only outside production.
    allow_fixtures: bool = field(default_factory=lambda: os.environ.get("AFIA_ENV", "staging") != "production")


settings = Settings()
