"""Sustained throughput of the token bucket, measured on a fake clock."""
import asyncio

import pytest

from promptpressure import rate_limit


@pytest.fixture
def clock(monkeypatch):
    class Clock:
        now = 0.0

    async def sleep(seconds):
        Clock.now += seconds

    monkeypatch.setattr(rate_limit.time, "monotonic", lambda: Clock.now)
    monkeypatch.setattr(rate_limit.asyncio, "sleep", sleep)
    return Clock


@pytest.mark.asyncio
@pytest.mark.parametrize("rate, burst", [(10.0, 10.0), (100.0, 100.0)])
async def test_sustained_rate_matches_configured_rate_after_burst(clock, rate, burst):
    bucket = rate_limit.TokenBucket(rate, burst)
    for _ in range(int(burst)):
        await bucket.acquire()
    assert clock.now == 0

    for _ in range(100):
        await bucket.acquire()

    assert 100 / clock.now == pytest.approx(rate)


@pytest.mark.asyncio
async def test_cancelled_wait_does_not_consume_a_token(clock, monkeypatch):
    bucket = rate_limit.TokenBucket(rate=10.0, capacity=1.0)
    await bucket.acquire()

    async def cancelled(seconds):
        raise asyncio.CancelledError

    with monkeypatch.context() as patch:
        patch.setattr(rate_limit.asyncio, "sleep", cancelled)
        with pytest.raises(asyncio.CancelledError):
            await bucket.acquire()

    clock.now += 0.1
    before = clock.now
    await bucket.acquire()
    assert clock.now == before
