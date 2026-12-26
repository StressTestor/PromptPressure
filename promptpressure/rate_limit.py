import asyncio
import heapq
import itertools
import time
from contextlib import asynccontextmanager
from typing import Dict, Union

from promptpressure.resilience import is_rate_limited

AUTO_CEILING = 10
GIVE_UP_SECONDS = 300

# Safe in parallel: call state is task-local, or there is none.
_AUTO_ADAPTERS = {
    "openrouter", "groq", "deepseek_native", "deepseek_chat", "deepseek_api", "mock",
}
# Run calls one after another, so extra requests only wait and time out.
_SERIAL_ADAPTERS = {"opencode_go", "ollama", "lmstudio"}


def _normalized(adapter: str) -> str:
    return adapter.lower().replace("-", "_").replace(" ", "_")


def default_workers(adapter: str) -> Union[int, str]:
    """Return what leaving ``max_workers`` out means for an adapter: "auto" or 1.

    Only hosted APIs that are safe in parallel get more than one request at a time.
    """
    name = _normalized(adapter)
    return "auto" if name in _AUTO_ADAPTERS and name != "mock" else 1


def resolve_auto_workers(adapter: str) -> Union[int, str]:
    """Return what ``max_workers: auto`` means for an adapter: "auto" or 1.

    Raises ValueError where running in parallel is unsafe or unverified.
    """
    name = _normalized(adapter)
    if name in _AUTO_ADAPTERS:
        return "auto"
    if name in _SERIAL_ADAPTERS:
        return 1
    raise ValueError(
        f"max_workers: auto is not supported by the {adapter} adapter; "
        "set a number from 1 to 10"
    )


def _retry_after(error):
    """Return the provider's Retry-After in seconds, or None if there is none.

    Capped at a minute, because a used-up daily quota can ask for hours.
    """
    try:
        seconds = float(error.response.headers["retry-after"])
    except (AttributeError, KeyError, ValueError):
        return None
    return min(seconds, 60.0) if seconds > 0 else None


class AdaptiveLimit:
    """Limit on concurrent provider calls that finds the provider's own limit.

    It starts at 2 and adds 1 per success. A rate-limit error halves it, and
    from the first one on it grows by about 1 per round of successful calls.
    Retry-After, or an error when the limit cannot drop further, pauses all
    calls. When nothing but rejections comes back for five minutes, as with a
    used-up quota, ``recoverable`` turns false until a call succeeds again.
    Callers wait in priority order, highest first.
    """

    def __init__(self, ceiling: int = AUTO_CEILING):
        self.ceiling = ceiling
        self.limit = 2.0
        self.peak = 0
        self.rate_limited = 0
        self.recoverable = True
        self._refused_since = None
        self._active = 0
        self._waiting = []
        self._order = itertools.count()
        self._resume = None  # timer that ends a pause

    @asynccontextmanager
    async def slot(self, priority: int = 0):
        """Hold one slot for one provider call; yields the seconds spent queued."""
        loop = asyncio.get_running_loop()
        queued_at = loop.time()
        ready = loop.create_future()
        heapq.heappush(self._waiting, (-priority, next(self._order), ready))
        self._admit()
        try:
            await ready
        except asyncio.CancelledError:
            if not ready.cancelled():  # cancelled after being given a slot
                self._release()
            raise
        try:
            yield loop.time() - queued_at
        except Exception as error:
            if is_rate_limited(error):
                self._cut(_retry_after(error))
            raise
        else:
            self.recoverable = True
            self._refused_since = None
            self.limit = min(
                self.ceiling, self.limit + (1 / self.limit if self.rate_limited else 1)
            )
        finally:
            self._release()

    def _cut(self, pause):
        loop = asyncio.get_running_loop()
        self.rate_limited += 1
        if pause is None and self.limit < 2:
            pause = 10.0
        self.limit = max(1.0, self.limit / 2)
        if self._refused_since is None:
            self._refused_since = loop.time()
        # Another call still running may be about to succeed.
        elif self._active == 1 and loop.time() - self._refused_since > GIVE_UP_SECONDS:
            self.recoverable = False
        if pause is None or not self.recoverable:
            return
        if self._resume is None or loop.time() + pause > self._resume.when():
            if self._resume is not None:
                self._resume.cancel()
            self._resume = loop.call_later(pause, self._unpause)

    def _unpause(self):
        self._resume = None
        self._admit()

    def _release(self):
        self._active -= 1
        self._admit()

    def _admit(self):
        while self._resume is None and self._waiting and self._active < int(self.limit):
            ready = heapq.heappop(self._waiting)[2]
            if not ready.done():
                ready.set_result(None)
                self._active += 1
                self.peak = max(self.peak, self._active)

    def stats(self) -> Dict[str, float]:
        return {
            "peak": self.peak,
            "final_limit": int(self.limit),
            "rate_limit_errors": self.rate_limited,
        }


class TokenBucket:
    def __init__(self, rate: float, capacity: float):
        """
        rate: tokens per second
        capacity: max tokens in the bucket
        """
        self.rate = rate
        self.capacity = capacity
        self.tokens = capacity
        self.last_update = time.monotonic()
        self._lock = asyncio.Lock()

    async def acquire(self, tokens: float = 1.0):
        async with self._lock:
            now = time.monotonic()
            elapsed = now - self.last_update
            self.last_update = now
            
            # Refill tokens
            new_tokens = elapsed * self.rate
            self.tokens = min(self.capacity, self.tokens + new_tokens)
            
            if self.tokens < tokens:
                wait_time = (tokens - self.tokens) / self.rate
                await asyncio.sleep(wait_time)
                self.tokens = 0
                # The wait paid for this token, so it must not also count as refill.
                self.last_update = now + wait_time
            else:
                self.tokens -= tokens

class AsyncRateLimiter:
    _limiters: Dict[str, TokenBucket] = {}
    
    @classmethod
    def configure_limiter(cls, key: str, rate: float, burst: float):
        """Pre-configure a limiter for a specific key."""
        cls._limiters[key] = TokenBucket(rate, burst)

    @classmethod
    def get_limiter(cls, key: str, default_rate: float = 10.0, default_burst: float = 10.0) -> TokenBucket:
        if key not in cls._limiters:
            cls._limiters[key] = TokenBucket(default_rate, default_burst)
        return cls._limiters[key]

    @classmethod
    async def wait(cls, key: str, rate: float = 10.0, burst: float = 10.0):
        # Allow run-time override if not configured, but prioritize existing config
        limiter = cls.get_limiter(key, rate, burst)
        await limiter.acquire()
