"""
Simple token-bucket rate limiter for Meta API calls.
Meta Graph API limits: ~200 calls/hour per app per user for most endpoints.
"""
import asyncio
import time


class RateLimiter:
    def __init__(self, calls_per_hour: int = 180) -> None:
        self._interval = 3600 / calls_per_hour
        self._last_call = 0.0

    async def acquire(self) -> None:
        now = time.monotonic()
        wait = self._interval - (now - self._last_call)
        if wait > 0:
            await asyncio.sleep(wait)
        self._last_call = time.monotonic()


meta_rate_limiter = RateLimiter()
