from redis.asyncio import Redis
from redis_fastapi import CacheBackend

from fastloom.cache.lifehooks import RedisHandler
from fastloom.cache.settings import RedisSettings


def test_redis_handler_exposes_decoded_bytes_and_cache_backend_clients():
    with RedisHandler.unbound():
        handler = RedisHandler(RedisSettings())

        assert isinstance(handler.redis, Redis)
        assert isinstance(handler.redis_bytes, Redis)
        assert handler.redis is not handler.redis_bytes
        assert handler.redis.connection_pool.max_connections == 2000
        assert handler.redis_bytes.connection_pool.max_connections == 2000
        assert handler.sync_redis.connection_pool.max_connections == 2000

        assert isinstance(handler.cache_backend, CacheBackend)


def test_redis_handler_respects_custom_and_url_max_connections():
    with RedisHandler.unbound():
        handler = RedisHandler(RedisSettings(REDIS_MAX_CONNECTIONS=512))
        assert handler.redis.connection_pool.max_connections == 512
        assert handler.redis_bytes.connection_pool.max_connections == 512
        assert handler.sync_redis.connection_pool.max_connections == 512

    with RedisHandler.unbound():
        handler = RedisHandler(
            RedisSettings(
                REDIS_URL="redis://localhost:6379/0?max_connections=333",
                REDIS_MAX_CONNECTIONS=2000,
            )
        )
        assert handler.redis.connection_pool.max_connections == 333
        assert handler.redis_bytes.connection_pool.max_connections == 333
        assert handler.sync_redis.connection_pool.max_connections == 333
