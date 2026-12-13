"""Cache backpressure must preserve extraction capacity and shared downloads."""

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
import yt_dlp

from src.cache.audio_cache import AudioCacheManager


def test_playlist_downloads_leave_executor_capacity(tmp_path, monkeypatch):
    release = threading.Event()
    guard = threading.Lock()
    active = peak = 0
    started = []

    async def scenario():
        nonlocal active, peak
        loop = asyncio.get_running_loop()
        loop.set_default_executor(ThreadPoolExecutor(max_workers=4))
        first_two = asyncio.Event()

        class Downloader:
            def __init__(self, options):
                self.target = Path(options["outtmpl"].replace("%(ext)s", "mp3"))

            def __enter__(self):
                return self

            def __exit__(self, *_):
                pass

            def download(self, urls):
                nonlocal active, peak
                with guard:
                    active += 1
                    peak = max(peak, active)
                    started.append(urls[0])
                    if len(started) == 2:
                        loop.call_soon_threadsafe(first_two.set)
                try:
                    if not release.wait(5):
                        raise TimeoutError("Test download was not released")
                    self.target.write_bytes(b"complete audio")
                    return 0
                finally:
                    with guard:
                        active -= 1

        monkeypatch.setattr("src.cache.audio_cache.MediaDL", Downloader)
        manager = AudioCacheManager(tmp_path)
        jobs = [asyncio.create_task(manager.download_and_cache(f"track{i}", "ignored"))
                for i in range(6)]
        try:
            await asyncio.wait_for(first_two.wait(), 2)
            # Real extraction shares this pool. It must start while downloads
            # are blocked, even when the playlist has queued many more tracks.
            assert await asyncio.wait_for(asyncio.to_thread(lambda: "extracted"), 1) == "extracted"
            assert len(started) == 2
        finally:
            release.set()
            results = await asyncio.gather(*jobs)
        assert results == [True] * 6
        assert peak == 2
        assert manager.get_cache_stats()["total_files"] == 6
        assert not manager._downloading

    asyncio.run(scenario())


async def test_queued_duplicate_and_cancelled_waiter_share_one_download(tmp_path, monkeypatch):
    manager = AudioCacheManager(tmp_path)
    calls = []

    class Downloader:
        def __init__(self, options):
            self.target = Path(options["outtmpl"].replace("%(ext)s", "mp3"))

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def download(self, urls):
            calls.extend(urls)
            self.target.write_bytes(b"complete audio")
            return 0

    monkeypatch.setattr("src.cache.audio_cache.MediaDL", Downloader)
    async with manager._download_slots, manager._download_slots:
        await manager.schedule_cache("queued", "ignored")
        shared = manager._downloading["queued"]
        waiter = asyncio.create_task(manager.download_and_cache("queued", "ignored"))
        await asyncio.sleep(0)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        assert not shared.done()
        assert not calls
        assert manager._downloading["queued"] is shared
    assert await shared
    assert len(calls) == 1
    assert not manager._downloading


async def test_waiting_download_rechecks_completed_cache(tmp_path, monkeypatch):
    manager = AudioCacheManager(tmp_path)
    # Occupy both slots without creating any background work.
    async with manager._download_slots, manager._download_slots:
        await manager.schedule_cache("queued", "ignored")
        pending = manager._downloading["queued"]
        await asyncio.sleep(0)
        manager._mp3_path("queued").write_bytes(b"completed while waiting")
    monkeypatch.setattr("src.cache.audio_cache.MediaDL", lambda _: pytest.fail("unnecessary extraction"))
    assert await pending
    assert manager._mp3_path("queued").read_bytes() == b"completed while waiting"


@pytest.mark.parametrize("fails", [False, True])
async def test_cancelled_worker_retains_slot_until_thread_stops(tmp_path, monkeypatch, fails):
    manager = AudioCacheManager(tmp_path)
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    release = threading.Event()
    calls = []

    class Downloader:
        def __init__(self, options):
            self.target = Path(options["outtmpl"].replace("%(ext)s", "mp3"))

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def download(self, urls):
            calls.append(urls[0])
            loop.call_soon_threadsafe(started.set)
            if not release.wait(5):
                raise TimeoutError("Test download was not released")
            self.target.write_bytes(b"audio")
            if fails and "cancelled" in urls[0]:
                raise yt_dlp.utils.DownloadError("HTTP Error 403")
            return 0

    monkeypatch.setattr("src.cache.audio_cache.MediaDL", Downloader)
    async with manager._download_slots:
        await manager.schedule_cache("cancelled", "ignored")
        worker = manager._downloading["cancelled"]
        await asyncio.wait_for(started.wait(), 2)
        worker.cancel()
        await asyncio.sleep(0)
        worker.cancel()
        await asyncio.sleep(0)
        assert not worker.done()
        await manager.schedule_cache("cancelled", "ignored")
        assert manager._downloading["cancelled"] is worker
        await manager.schedule_cache("next", "ignored")
        following = manager._downloading["next"]
        try:
            await asyncio.sleep(0)
            assert len(calls) == 1
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await worker
        assert await following
    assert len(calls) == 2
    assert not manager.is_cached("cancelled")
    assert not list(tmp_path.glob("cancelled.tmp.*"))
    assert manager.is_cached("next")
    assert not manager._downloading


async def test_retry_backoff_leaves_slots_for_other_tracks(tmp_path, monkeypatch):
    manager = AudioCacheManager(tmp_path)
    backoff = asyncio.Event()
    retry = asyncio.Event()
    waiting = 0
    calls = {}

    class Downloader:
        def __init__(self, options):
            self.target = Path(options["outtmpl"].replace("%(ext)s", "mp3"))

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def download(self, urls):
            track = self.target.name.split(".", 1)[0]
            calls[track] = calls.get(track, 0) + 1
            self.target.write_bytes(b"audio")
            if track in {"first", "second"} and calls[track] == 1:
                raise yt_dlp.utils.DownloadError("HTTP Error 403")
            return 0

    async def sleep(delay):
        nonlocal waiting
        assert delay == 2
        waiting += 1
        if waiting == 2:
            backoff.set()
        await retry.wait()

    monkeypatch.setattr("src.cache.audio_cache.MediaDL", Downloader)
    monkeypatch.setattr("src.cache.audio_cache.asyncio.sleep", sleep)
    jobs = [asyncio.create_task(manager.download_and_cache(name, "ignored"))
            for name in ("first", "second")]
    try:
        await asyncio.wait_for(backoff.wait(), 2)
        assert await asyncio.wait_for(manager.download_and_cache("next", "ignored"), 2)
        assert calls == {"first": 1, "second": 1, "next": 1}
    finally:
        retry.set()
        results = await asyncio.gather(*jobs)
    assert results == [True, True]
    assert calls == {"first": 2, "second": 2, "next": 1}
