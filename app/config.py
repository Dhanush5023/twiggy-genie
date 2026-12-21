"""Environment-driven application configuration."""

from __future__ import annotations

import os
from dataclasses import dataclass
from decimal import Decimal
from functools import lru_cache
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(PROJECT_ROOT / ".env", override=False)


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return int(raw)


def _env_decimal(name: str, default: str) -> Decimal:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return Decimal(default)
    return Decimal(raw)


@dataclass(frozen=True)
class Settings:
    app_env: str
    app_name: str
    secret_key: str
    database_url: str
    token_ttl_hours: int
    eval_token_ttl_hours: int
    confirmation_ttl_seconds: int
    high_value_threshold: Decimal
    delivery_fee: Decimal
    order_step_seconds: int
    dataset_path: str
    llm_provider: str
    llm_api_key: str
    llm_base_url: str
    llm_model: str

    @property
    def is_production(self) -> bool:
        return self.app_env.lower() == "production"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    app_env = os.getenv("APP_ENV", "development").strip()
    secret_key = os.getenv("SECRET_KEY", "").strip()
    db_url = os.getenv(
        "DATABASE_URL", f"sqlite:///{(PROJECT_ROOT / 'twiggy_genie.db').as_posix()}"
    ).strip()

    if app_env.lower() == "production":
        if (
            not secret_key
            or secret_key == "replace-with-a-long-random-secret"
            or len(secret_key) < 32
        ):
            raise RuntimeError(
                "SECRET_KEY must be set to a strong value (>= 32 chars) in production."
            )
        if not os.getenv("DATABASE_URL", "").strip() or "USER:PASSWORD@HOST" in db_url:
            raise RuntimeError(
                "DATABASE_URL must be explicitly configured with a real database in production."
            )
        allow_sqlite_prod = os.getenv("ALLOW_SQLITE_IN_PROD", "").strip().lower() in (
            "1",
            "true",
            "yes",
        )
        if db_url.startswith("sqlite") and not allow_sqlite_prod:
            raise RuntimeError(
                "SQLite is disallowed in production (set PostgreSQL DATABASE_URL or "
                "explicitly set ALLOW_SQLITE_IN_PROD=true)."
            )
    elif not secret_key:
        secret_key = "dev-only-ephemeral-secret-change-in-prod"

    # Render / Railway sometimes supply postgres:// which SQLAlchemy 2.x rejects
    if db_url.startswith("postgres://"):
        db_url = "postgresql+psycopg://" + db_url[len("postgres://") :]
    elif db_url.startswith("postgresql://") and "+psycopg" not in db_url:
        db_url = "postgresql+psycopg://" + db_url[len("postgresql://") :]

    return Settings(
        app_env=app_env,
        app_name=os.getenv("APP_NAME", "Twiggy Genie").strip(),
        secret_key=secret_key,
        database_url=db_url,
        token_ttl_hours=_env_int("TOKEN_TTL_HOURS", 24),
        eval_token_ttl_hours=_env_int("EVAL_TOKEN_TTL_HOURS", 24),
        confirmation_ttl_seconds=_env_int("CONFIRMATION_TTL_SECONDS", 300),
        high_value_threshold=_env_decimal("HIGH_VALUE_THRESHOLD_INR", "2000.00"),
        delivery_fee=_env_decimal("DELIVERY_FEE_INR", "29.00"),
        order_step_seconds=_env_int("ORDER_STEP_SECONDS", 15),
        dataset_path=os.getenv("DATASET_PATH", str(PROJECT_ROOT / "dataset" / "twiggy_genie_v1")),
        llm_provider=os.getenv("LLM_PROVIDER", "none").strip().lower(),
        llm_api_key=os.getenv("LLM_API_KEY", "").strip(),
        llm_base_url=os.getenv("LLM_BASE_URL", "").strip(),
        llm_model=os.getenv("LLM_MODEL", "").strip(),
    )
