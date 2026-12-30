import asyncio

from app.limits import Jobs, Throttle


def test_throttle_counts_each_key_separately_and_resets_after_the_window():
    now = [0.0]
    throttle = Throttle(2, 60, clock=lambda: now[0])
    assert [throttle.retry_after("a") for _ in range(3)] == [None, None, 60]
    assert throttle.retry_after("b") is None
    now[0] = 45.5
    assert throttle.retry_after("a") == 15
    now[0] = 60
    assert throttle.retry_after("a") is None


def test_throttle_memory_is_bounded():
    throttle = Throttle(1, 60, max_keys=10)
    for number in range(1000):
        throttle.retry_after(str(number))
    assert len(throttle._windows) <= 11


def test_failed_jobs_are_logged_without_their_message(caplog):
    async def fail():
        raise ValueError("person@example.test")

    async def run():
        jobs = Jobs(limit=1)
        jobs.start(fail())
        assert jobs.full
        await jobs.drain()
        await asyncio.sleep(0)
        assert not jobs.full

    asyncio.run(run())
    assert caplog.messages == ["background work failed: ValueError"]


def test_drain_waits_for_running_jobs():
    done = []

    async def work():
        await asyncio.sleep(0.01)
        done.append(True)

    async def run():
        jobs = Jobs()
        jobs.start(work())
        await jobs.drain()

    asyncio.run(run())
    assert done == [True]
