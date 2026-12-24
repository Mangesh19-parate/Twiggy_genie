import os
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlparse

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

    def effective_mcp_url(self) -> str:
        """Align loopback MCP_URL with platform-assigned PORT when running on Render/Docker."""
        raw = self.mcp_url.strip()
        port = (os.environ.get("PORT") or "").strip()
        if port.isdigit():
            parsed = urlparse(raw)
            if parsed.hostname in {"127.0.0.1", "localhost"} and parsed.port != int(port):
                path = parsed.path or "/mcp"
                return f"http://{parsed.hostname}:{port}{path}"
        return raw


@lru_cache
def get_settings() -> Settings:
    return Settings()


def validate_production_settings(settings: Settings) -> list[str]:
    """Validate required settings for public production deployment."""
    errors: list[str] = []
    if settings.environment.lower() != "production":
        errors.append("ENVIRONMENT must be 'production'.")
    if settings.demo_mode:
        errors.append("DEMO_MODE must be false in production.")
    if not settings.cookie_secure:
        errors.append("COOKIE_SECURE must be true in production.")

    db = settings.database_url.strip()
    if (
        not db.startswith(("postgresql", "postgres://"))
        or "localhost:5432" in db
        or "127.0.0.1" in db
        or "USER:PASSWORD@HOST" in db
    ):
        errors.append("DATABASE_URL must point to a managed PostgreSQL instance.")

    key = settings.groq_api_key.strip()
    if not key or key.lower().startswith("your_") or "placeholder" in key.lower():
        errors.append("GROQ_API_KEY must be set to a live key.")

    mcp_parsed = urlparse(settings.mcp_url.strip())
    if (
        mcp_parsed.scheme not in {"http", "https"}
        or not mcp_parsed.netloc
        or not mcp_parsed.path.endswith("/mcp")
    ):
        errors.append("MCP_URL must be an http/https URL ending in /mcp.")

    hosts = settings.hosts_list()
    if not hosts or any("*" in h for h in hosts):
        errors.append("ALLOWED_HOSTS must list explicit hostnames without wildcards.")

    origins = settings.origins_list()
    if not origins or any("*" in o or not o.startswith("https://") for o in origins):
        errors.append("ALLOWED_ORIGINS must list explicit https:// origins without wildcards.")

    return errors
