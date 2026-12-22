from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

_API_ENV = Path(__file__).resolve().parents[2] / ".env"


class Settings(BaseSettings):
    """Application settings loaded from environment / .env."""

    model_config = SettingsConfigDict(
        env_file=(str(_API_ENV), ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    database_url: str = "postgresql+asyncpg://postgres:postgres@localhost:5432/postgres"
    groq_api_key: str = ""
    groq_model: str = "openai/gpt-oss-120b"
    groq_fallback_model: str = "openai/gpt-oss-20b"
    allowed_origins: str = "http://localhost:3000"
    allowed_hosts: str = "localhost:8000,127.0.0.1:8000"
    mcp_url: str = "http://127.0.0.1:8000/mcp"
    enforce_hours: bool = False
    delivery_speed_kmph: float = 25.0
    sim_stage_seconds: int = 30
    cookie_secure: bool = False
    eval_user_cap: int = 500
    demo_mode: bool = False
    environment: str = "development"

    def origins_list(self) -> list[str]:
        return [o.strip() for o in self.allowed_origins.split(",") if o.strip()]

    def hosts_list(self) -> list[str]:
        return [h.strip() for h in self.allowed_hosts.split(",") if h.strip()]


@lru_cache
def get_settings() -> Settings:
    return Settings()
