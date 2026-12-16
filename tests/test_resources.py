import asyncio

import app
import resources


def test_threads_follow_idle_cpu(monkeypatch):
    monkeypatch.setattr(resources, "_LOGICAL", 16)
    monkeypatch.setattr(resources, "_PHYSICAL", 8)
    monkeypatch.setattr(resources.psutil, "cpu_percent", lambda interval=None: 0.0)
    assert (resources.render_threads(), resources.model_threads()) == (15, 8)
    monkeypatch.setattr(resources.psutil, "cpu_percent", lambda interval=None: 100.0)
    assert (resources.render_threads(), resources.model_threads()) == (4, 4)


def test_low_memory_shrinks_the_batch_and_holds_the_next_song(monkeypatch):
    monkeypatch.setenv("LYRIC_JOB_CONCURRENCY", "3")
    monkeypatch.setattr(app, "_MEMORY_RETRY_SECONDS", 0.01)
    free = [2.0]
    monkeypatch.setattr(resources, "free_gb", lambda: free[0])
    assert resources.batch_size() == 1

    async def run():
        gate = app._get_gate()
        await gate.acquire()  # the first song starts however little is free
        second = asyncio.create_task(gate.acquire())
        await asyncio.sleep(0.05)
        assert not second.done()
        free[0] = 8.0
        assert await asyncio.wait_for(second, 1) == 2

    asyncio.run(run())
