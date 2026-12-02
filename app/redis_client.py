import redis.asyncio as aioredis

from .config import settings

redis = aioredis.from_url(
    settings.redis_url,
    decode_responses=True,
    protocol=2,
    socket_keepalive=True,
    health_check_interval=30,
)
