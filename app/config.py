from pydantic_settings import BaseSettings
from pydantic import Field, field_validator
from typing import Optional


class Settings(BaseSettings):
    anthropic_api_key: str
    database_url: str = "postgresql+asyncpg://megaai:megaai_secret@db:5432/megaai"
    redis_url: str = "redis://redis:6379"
    log_level: str = "INFO"
    environment: str = "development"

    worker_concurrency: int = Field(2, ge=1)
    worker_lease_seconds: float = Field(30, gt=0)
    worker_max_attempts: int = Field(3, ge=1)
    mock_latency_seconds: float = 0

    @field_validator("database_url")
    @classmethod
    def async_driver(cls, value: str) -> str:
        return value.replace("postgres://", "postgresql+asyncpg://", 1) if value.startswith("postgres://") else value

    # Agent context budgets (in tokens)
    orchestrator_budget: int = 8000
    decomposition_budget: int = 4000
    retrieval_budget: int = 6000
    critique_budget: int = 4000
    synthesis_budget: int = 6000
    compression_budget: int = 3000

    # Tool settings
    tool_timeout_seconds: int = 30
    tool_max_retries: int = 2

    class Config:
        env_file = ".env"
        extra = "ignore"


settings = Settings()
