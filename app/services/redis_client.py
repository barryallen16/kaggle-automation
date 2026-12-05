import asyncio
from contextlib import asynccontextmanager, contextmanager

import config
import redis

_client: redis.Redis | None = None
_client_url: str = ""


def get_redis() -> redis.Redis | None:
    global _client, _client_url
    url = (getattr(config, "REDIS_URL", "") or "").strip()
    if not url:
        return None
    if _client is None or _client_url != url:
        if _client is not None:
            try:
                _client.close()
            except Exception:
                pass
        _client = redis.Redis.from_url(url, decode_responses=True)
        _client_url = url
    return _client


def reset_redis_client() -> None:
    global _client, _client_url
    if _client is not None:
        try:
            _client.close()
        except Exception:
            pass
    _client = None
    _client_url = ""


@contextmanager
def distributed_lock(
    name: str,
    ttl_seconds: int = 120,
    blocking: bool = True,
    blocking_timeout: float = 10.0,
):
    client = get_redis()
    if client is None:
        yield True
        return
    lock = client.lock(
        f"lock:{name}",
        timeout=ttl_seconds,
        blocking=blocking,
        blocking_timeout=blocking_timeout if blocking else None,
    )
    acquired = lock.acquire(blocking=blocking)
    try:
        yield acquired
    finally:
        if acquired:
            try:
                lock.release()
            except Exception:
                pass


@asynccontextmanager
async def async_distributed_lock(
    name: str,
    ttl_seconds: int = 120,
    blocking_timeout: float = 30.0,
):
    client = get_redis()
    if client is None:
        yield True
        return
    lock = client.lock(
        f"lock:{name}",
        timeout=ttl_seconds,
        blocking=True,
        blocking_timeout=blocking_timeout,
    )
    acquired = await asyncio.to_thread(lock.acquire, True)
    try:
        yield acquired
    finally:
        if acquired:
            try:
                await asyncio.to_thread(lock.release)
            except Exception:
                pass
