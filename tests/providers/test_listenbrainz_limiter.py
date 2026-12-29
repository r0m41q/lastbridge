import asyncio

import pytest
from support.clock import FakeTime

from lastbridge.providers.listenbrainz.limiter import Limiter


def limiter(time):
    return Limiter(clock=time.clock, sleep=time.sleep)


async def start(limit, time, starts, name, priority="background"):
    await limit.turn(priority)
    starts.append((name, time.now))


def test_request_starts_are_one_second_apart():
    async def scenario():
        time, starts = FakeTime(), []
        limit = limiter(time)
        tasks = [
            asyncio.create_task(start(limit, time, starts, name))
            for name in "abcde"
        ]
        await time.run(*tasks)
        return starts

    assert asyncio.run(scenario()) == [
        ("a", 0.0),
        ("b", 1.0),
        ("c", 2.0),
        ("d", 3.0),
        ("e", 4.0),
    ]


def test_spacing_counts_from_the_previous_start():
    async def scenario():
        time, starts = FakeTime(), []
        limit = limiter(time)
        await time.run(asyncio.create_task(start(limit, time, starts, "a")))
        time.now = 0.4
        await time.run(asyncio.create_task(start(limit, time, starts, "b")))
        time.now = 5.0
        await time.run(asyncio.create_task(start(limit, time, starts, "c")))
        return starts

    assert asyncio.run(scenario()) == [("a", 0.0), ("b", 1.0), ("c", 5.0)]


def test_interactive_requests_start_before_waiting_background_work():
    async def scenario():
        time, starts = FakeTime(), []
        limit = limiter(time)
        tasks = [
            asyncio.create_task(start(limit, time, starts, name))
            for name in ("mix-1", "mix-2", "mix-3")
        ]
        await time.settle()
        tasks.append(
            asyncio.create_task(
                start(limit, time, starts, "radio", "interactive")
            )
        )
        await time.run(*tasks)
        return starts

    assert asyncio.run(scenario()) == [
        ("mix-1", 0.0),
        ("radio", 1.0),
        ("mix-2", 2.0),
        ("mix-3", 3.0),
    ]


def test_rate_limit_pauses_every_priority_for_reset_in():
    async def scenario():
        time, starts = FakeTime(), []
        limit = limiter(time)
        await time.run(asyncio.create_task(start(limit, time, starts, "a")))
        limit.observe(429, {"X-RateLimit-Reset-In": "7"})
        tasks = [
            asyncio.create_task(start(limit, time, starts, "b")),
            asyncio.create_task(
                start(limit, time, starts, "radio", "interactive")
            ),
        ]
        await time.run(*tasks)
        return starts

    assert asyncio.run(scenario()) == [
        ("a", 0.0),
        ("radio", 7.0),
        ("b", 8.0),
    ]


@pytest.mark.parametrize(
    "status,headers,resume",
    [
        (429, {}, 10.0),
        (429, {"X-RateLimit-Reset-In": "soon"}, 10.0),
        (429, {"X-RateLimit-Reset-In": "-3"}, 10.0),
        (200, {"x-ratelimit-remaining": "0"}, 10.0),
        (
            200,
            {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset-In": "4"},
            4.0,
        ),
        (200, {"X-RateLimit-Remaining": "3"}, 1.0),
        # Never longer than an hour.
        (429, {"X-RateLimit-Reset-In": "99999"}, 3600.0),
        (503, {"X-RateLimit-Reset-In": "30"}, 1.0),
    ],
)
def test_rate_limit_headers(status, headers, resume):
    async def scenario():
        time, starts = FakeTime(), []
        limit = limiter(time)
        await time.run(asyncio.create_task(start(limit, time, starts, "a")))
        limit.observe(status, headers)
        await time.run(asyncio.create_task(start(limit, time, starts, "b")))
        return starts[-1][1]

    assert asyncio.run(scenario()) == resume


def test_pause_received_while_waiting_delays_the_next_start():
    async def scenario():
        time, starts = FakeTime(), []
        limit = limiter(time)
        await time.run(asyncio.create_task(start(limit, time, starts, "a")))
        waiting = asyncio.create_task(start(limit, time, starts, "b"))
        await time.settle()
        limit.observe(429, {"X-RateLimit-Reset-In": "7"})
        await time.run(waiting)
        return starts

    assert asyncio.run(scenario()) == [("a", 0.0), ("b", 7.0)]


def test_cancelled_waiter_gives_up_its_place():
    async def scenario():
        time, starts = FakeTime(), []
        limit = limiter(time)
        await time.run(asyncio.create_task(start(limit, time, starts, "a")))
        cancelled = asyncio.create_task(start(limit, time, starts, "b"))
        later = asyncio.create_task(start(limit, time, starts, "c"))
        await time.settle()
        cancelled.cancel()
        await time.run(cancelled, later)
        return starts, cancelled.cancelled()

    starts, cancelled = asyncio.run(scenario())
    assert cancelled
    assert starts == [("a", 0.0), ("c", 1.0)]


def test_unknown_priority_is_rejected():
    async def scenario():
        await Limiter().turn("urgent")

    with pytest.raises(KeyError):
        asyncio.run(scenario())
