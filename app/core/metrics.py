import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
os.environ.setdefault("PROMETHEUS_MULTIPROC_DIR", str(ROOT / "data" / "prom"))
Path(os.environ["PROMETHEUS_MULTIPROC_DIR"]).mkdir(parents=True, exist_ok=True)

from prometheus_client import (  # noqa: E402
    CONTENT_TYPE_LATEST,
    CollectorRegistry,
    Counter,
    Histogram,
    generate_latest,
    multiprocess,
)

API_REQUESTS = Counter(
    "novels_api_requests_total",
    "API requests",
    ["method", "path", "status"],
)
API_DURATION = Histogram(
    "novels_api_request_duration_seconds",
    "API request duration in seconds",
    ["method", "path"],
    buckets=(0.01, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60, 120, 300),
)
CHAT_TOTAL = Counter("novels_chat_total", "Chat completions", ["status"])
CHAT_DURATION = Histogram(
    "novels_chat_duration_seconds",
    "Chat stream duration in seconds",
    buckets=(1, 2.5, 5, 10, 20, 30, 60, 120, 300, 600),
)
CHAT_FIRST_TOKEN = Histogram(
    "novels_chat_first_token_seconds",
    "Time to first token in seconds",
    buckets=(0.1, 0.25, 0.5, 1, 2, 3, 5, 10, 20),
)
COMPRESSION_TOTAL = Counter(
    "novels_compression_total", "Compression jobs", ["kind", "status"]
)
COMPRESSION_DURATION = Histogram(
    "novels_compression_duration_seconds",
    "Compression job duration in seconds",
    ["kind"],
    buckets=(1, 5, 15, 30, 60, 120, 300, 600, 1800),
)


def render() -> tuple[bytes, str]:
    registry = CollectorRegistry()
    multiprocess.MultiProcessCollector(registry)
    return generate_latest(registry), CONTENT_TYPE_LATEST
