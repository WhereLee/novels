import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")


def _int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, ""))
    except ValueError:
        return default


@dataclass(frozen=True)
class Settings:
    api_key: str = os.getenv("MIMO_API_KEY", "").strip()
    base_url: str = os.getenv(
        "MIMO_BASE_URL", "https://token-plan-cn.xiaomimimo.com/v1"
    ).strip()
    model_default: str = os.getenv("MIMO_MODEL_DEFAULT", "mimo-v2.6-pro").strip()
    model_alt: str = os.getenv("MIMO_MODEL_ALT", "mimo-v2.6-flash").strip()
    database_url: str = os.getenv("DATABASE_URL", "").strip()
    redis_url: str = os.getenv("REDIS_URL", "redis://127.0.0.1:6379/0").strip()
    session_ttl: int = _int("SESSION_TTL_SECONDS", 604800)
    app_origin: str = os.getenv("APP_ORIGIN", "http://127.0.0.1:8000").strip()


settings = Settings()
