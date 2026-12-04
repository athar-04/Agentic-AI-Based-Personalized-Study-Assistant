"""Redis-backed memory manager for AI context"""

import json
import os
from typing import Any

import redis.asyncio as aioredis
from redis.exceptions import RedisError


class MemoryManager:
    def __init__(self):
        self.redis = aioredis.from_url(
            os.getenv("REDIS_URL", "redis://localhost:6379"),
            encoding="utf-8",
            decode_responses=True,
        )
        self.ttl = int(os.getenv("AI_CONTEXT_TTL_SECONDS", "3600"))

    async def get_context(self, user_id: str) -> dict[str, Any]:
        key = f"ai:context:{user_id}"
        try:
            data = await self.redis.get(key)
            return json.loads(data) if data else {}
        except (RedisError, OSError, json.JSONDecodeError):
            return {}

    async def update_context(self, user_id: str, update: dict[str, Any]) -> None:
        if not update:
            return
        key = f"ai:context:{user_id}"
        try:
            current = await self.get_context(user_id)
            safe_update = {}
            for key, value in list(update.items())[:20]:
                if isinstance(value, (str, int, float, bool)) or value is None:
                    safe_update[key] = value
            current.update(safe_update)
            if len(json.dumps(current)) > 64_000:
                current = dict(list(current.items())[-20:])
            await self.redis.setex(key, self.ttl, json.dumps(current))
        except (RedisError, OSError, json.JSONDecodeError):
            return

    async def clear_context(self, user_id: str) -> None:
        await self.redis.delete(f"ai:context:{user_id}")
