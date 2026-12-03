"""Test environment bootstrap.

Must be imported *before* any ``app.*`` module: ``app.core.config`` reads the
environment at import time (dataclass field defaults) and ``app.core.db`` /
``app.core.redis`` build engines/clients from those values immediately.

Safety rules enforced here:
* the database name must be ``novels_test`` (never ``novels``);
* the Redis database index must be ``13`` (never ``0``).
"""

from __future__ import annotations

import os
import pathlib
import tempfile
from urllib.parse import urlsplit, urlunsplit

ROOT = pathlib.Path(__file__).resolve().parents[1]

TEST_DB_NAME = "novels_test"
TEST_REDIS_DB = 13
MAX_REDIS_DB = 15
BASE_URL = "http://127.0.0.1:8000"

RESET_TABLES = "users, conversations, messages, compressions"


def _parse_dotenv(path: pathlib.Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def _with_database(url: str, database: str) -> str:
    parts = urlsplit(url)
    return urlunsplit(
        ("postgresql+asyncpg", parts.netloc, "/" + database, parts.query, "")
    )


def _with_redis_db(url: str, db: int) -> str:
    parts = urlsplit(url)
    return urlunsplit(("redis", parts.netloc, f"/{db}", parts.query, ""))


def configure() -> dict[str, str]:
    """Point the application at throw-away infrastructure.

    Precedence for the database URL:
    1. ``TEST_DATABASE_URL`` — explicit test database (must be ``novels_test``);
       lets CI pass a bootstrap URL via ``DATABASE_URL`` while tests stay guarded.
    2. ``DATABASE_URL`` from env/.env — rewritten to ``novels_test``; a URL that
       already targets ``novels_test`` is accepted as-is (idempotent re-init).
    """
    dotenv = _parse_dotenv(ROOT / ".env")

    explicit_test = os.environ.get("TEST_DATABASE_URL", "").strip()
    prod_db_url = os.environ.get("DATABASE_URL") or dotenv.get("DATABASE_URL", "")
    if not explicit_test and not prod_db_url:
        raise RuntimeError("DATABASE_URL missing from environment/.env")

    if explicit_test:
        if urlsplit(explicit_test).path.lstrip("/") != TEST_DB_NAME:
            raise RuntimeError(
                "TEST_DATABASE_URL must target the test database "
                f"{TEST_DB_NAME}, got {urlsplit(explicit_test).path}"
            )
        test_db_url = _with_database(explicit_test, TEST_DB_NAME)
    else:
        test_db_url = _with_database(prod_db_url, TEST_DB_NAME)

    redis_url = os.environ.get("REDIS_URL") or dotenv.get(
        "REDIS_URL", "redis://127.0.0.1:6379/0"
    )
    test_redis_url = _with_redis_db(redis_url, TEST_REDIS_DB)

    # Paranoia: never let the suite touch production targets.
    assert urlsplit(test_db_url).path.lstrip("/") == TEST_DB_NAME
    assert urlsplit(test_redis_url).path.lstrip("/") == str(TEST_REDIS_DB)
    assert TEST_REDIS_DB != 0

    os.environ["DATABASE_URL"] = test_db_url
    os.environ["REDIS_URL"] = test_redis_url
    os.environ["APP_ORIGIN"] = BASE_URL
    os.environ["MIMO_API_KEY"] = "test"
    os.environ["MIMO_BASE_URL"] = "http://127.0.0.1:9/v1"  # unreachable on purpose
    os.environ["SESSION_TTL_SECONDS"] = "604800"

    # Keep prometheus multiprocess files out of data/prom (used by the live
    # production instance) and inside a single, reused test directory.
    prom_dir = pathlib.Path(os.environ.get("PROMETHEUS_MULTIPROC_DIR", ""))
    if prom_dir.name != "novels_test_prom":
        prom_dir = pathlib.Path(tempfile.gettempdir()) / "novels_test_prom"
        prom_dir.mkdir(parents=True, exist_ok=True)
        for stale in prom_dir.iterdir():
            if stale.is_file():
                stale.unlink(missing_ok=True)
        os.environ["PROMETHEUS_MULTIPROC_DIR"] = str(prom_dir)

    return {
        "database_url": test_db_url,
        "redis_url": test_redis_url,
        "prom_dir": str(prom_dir),
    }
