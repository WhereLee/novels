import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")


@dataclass(frozen=True)
class Settings:
    api_key: str = os.getenv("MIMO_API_KEY", "").strip()
    base_url: str = os.getenv(
        "MIMO_BASE_URL", "https://token-plan-cn.xiaomimimo.com/v1"
    ).strip()
    model_default: str = os.getenv("MIMO_MODEL_DEFAULT", "mimo-v2.6-pro").strip()
    model_alt: str = os.getenv("MIMO_MODEL_ALT", "mimo-v2.6-flash").strip()
    db_path: Path = field(
        default_factory=lambda: Path(
            os.getenv("DB_PATH", str(ROOT / "data" / "chat.db"))
        )
    )


settings = Settings()
