import asyncio

import pytest

from app.jobs import DynamicLimiter
from app.logs import redact
from app.settings_store import runtime


def test_limiter_caps_concurrency_and_grows_live():
    async def go():
        limiter = DynamicLimiter(1)
        running, peak = 0, 0
        release = asyncio.Event()

        async def work():
            nonlocal running, peak
            await limiter.acquire()
            running += 1
            peak = max(peak, running)
            await release.wait()
            running -= 1
            limiter.release()

        tasks = [asyncio.create_task(work()) for _ in range(4)]
        await asyncio.sleep(0.05)
        assert running == 1
        limiter.set_limit(3)  # waiting workers must be let through
        await asyncio.sleep(0.05)
        assert running == 3
        release.set()
        await asyncio.gather(*tasks)
        return peak

    assert asyncio.run(go()) == 3


def test_limiter_never_below_one():
    assert DynamicLimiter(0).limit == 1


def test_settings_clamp_and_coerce(runtime_values):
    knob = runtime._by_key["max_concurrent"]
    assert runtime.coerce(knob, "99") == knob.maximum
    assert runtime.coerce(knob, -5) == knob.minimum
    assert runtime.coerce(runtime._by_key["auto_retry"], "off") is False
    with pytest.raises(ValueError):
        runtime.coerce(knob, "lots")


def test_settings_reject_bad_filter(runtime_values):
    with pytest.raises(ValueError, match="not a valid pattern"):
        runtime.coerce(runtime._by_key["title_filters"], "ok\n/(broken/")


def test_unknown_settings_are_ignored(runtime_values):
    assert runtime.update({"nonsense": 1}) == {}


def test_redaction():
    line = "Cookie: sid=secret\r\nhttps://cdn/v.m3u8?id=4&token=abc&sig=def"
    out = redact(line)
    assert "secret" not in out and "abc" not in out and "def" not in out
    assert "id=4" in out
