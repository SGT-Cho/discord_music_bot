"""Cache recovery tests with the same 403 raised by yt-dlp in production."""

import asyncio
import logging
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
import yt_dlp

from src.cache.audio_cache import AudioCacheManager


@pytest.fixture
def manager(tmp_path):
    instance = AudioCacheManager(str(tmp_path))
    instance.notifier = AsyncMock()
    return instance


@pytest.fixture
def downloads(monkeypatch):
    class Downloads:
        outcomes = []
        instances = []
        urls = []
        partials_seen = []

        def __init__(self, options):
            self.options = options
            self.closed = False
            self.instances.append(self)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.closed = True

        def download(self, urls):
            self.urls.append(urls)
            target = Path(self.options["outtmpl"].replace("%(ext)s", "mp3"))
            self.partials_seen.append(list(target.parent.glob("*.tmp.*")))
            outcome = self.outcomes.pop(0)
            if isinstance(outcome, Exception):
                target.write_bytes(b"incomplete audio")
                target.with_suffix(".webm.part").write_bytes(b"partial")
                raise outcome
            if outcome == "missing":
                target.with_suffix(".webm.part").write_bytes(b"partial")
                return 0
            if isinstance(outcome, int):
                return outcome
            target.write_bytes(outcome)
            return 0

    monkeypatch.setattr("src.cache.audio_cache.yt_dlp.YoutubeDL", Downloads)
    return Downloads


@pytest.fixture
def sleep(monkeypatch):
    mock = AsyncMock()
    monkeypatch.setattr("src.cache.audio_cache.asyncio.sleep", mock)
    return mock


@pytest.mark.asyncio
async def test_403_reextracts_and_discards_partial_audio(manager, downloads, sleep):
    downloads.outcomes = [
        yt_dlp.utils.DownloadError("unable to download video data: HTTP Error 403: Forbidden"),
        b"complete audio",
    ]
    assert await manager.download_and_cache("track", "https://www.youtube.com/watch?v=track")
    assert Path(manager.get("track")).read_bytes() == b"complete audio"
    assert len(downloads.instances) == 2
    assert all(instance.closed for instance in downloads.instances)
    assert all(instance.options["cachedir"] is False for instance in downloads.instances)
    assert downloads.partials_seen == [[], []]
    sleep.assert_awaited_once_with(2)
    manager.notifier.notify_ops_exception.assert_not_awaited()
    assert not manager._downloading


@pytest.mark.asyncio
async def test_persistent_403_is_bounded_and_reports_once(manager, downloads, sleep):
    downloads.outcomes = [yt_dlp.utils.DownloadError("HTTP Error 403: Forbidden") for _ in range(3)]
    assert not await manager.download_and_cache("track", "https://www.youtube.com/watch?v=track")
    assert len(downloads.instances) == 3
    assert [call.args[0] for call in sleep.await_args_list] == [2, 4]
    manager.notifier.notify_ops_exception.assert_awaited_once()
    assert list(manager.cache_dir.iterdir()) == []
    assert not manager._downloading


@pytest.mark.parametrize("error", [
    yt_dlp.utils.DownloadError("HTTP Error 404: Not Found"),
    yt_dlp.utils.DownloadError("Video unavailable"),
    PermissionError("Permission denied"),
])
@pytest.mark.asyncio
async def test_permanent_errors_do_not_retry(manager, downloads, sleep, error):
    downloads.outcomes = [error]
    assert not await manager.download_and_cache("track", "https://www.youtube.com/watch?v=track")
    assert len(downloads.instances) == 1
    sleep.assert_not_awaited()
    manager.notifier.notify_ops_exception.assert_awaited_once()
    assert list(manager.cache_dir.iterdir()) == []


@pytest.mark.asyncio
async def test_missing_mp3_cannot_publish_stale_partial(manager, downloads, sleep):
    manager._tmp_path("track").write_bytes(b"stale incomplete audio")
    downloads.outcomes = ["missing"]
    assert not await manager.download_and_cache("track", "https://www.youtube.com/watch?v=track")
    assert manager.get("track") is None
    assert list(manager.cache_dir.iterdir()) == []
    manager.notifier.notify_ops.assert_awaited_once()


@pytest.mark.asyncio
async def test_nonzero_downloader_status_is_failure(manager, downloads, sleep):
    downloads.outcomes = [1]
    assert not await manager.download_and_cache("track", "https://www.youtube.com/watch?v=track")
    manager.notifier.notify_ops_exception.assert_awaited_once()


@pytest.mark.asyncio
async def test_concurrent_requests_share_recovery(manager, downloads, sleep):
    downloads.outcomes = [yt_dlp.utils.DownloadError("HTTP Error 403: Forbidden"), b"complete audio"]
    results = await asyncio.gather(*[
        manager.download_and_cache("track", "https://www.youtube.com/watch?v=track") for _ in range(3)
    ])
    assert results == [True, True, True]
    assert len(downloads.instances) == 2
    manager.notifier.notify_ops_exception.assert_not_awaited()


@pytest.mark.asyncio
async def test_cached_track_does_not_download(manager, downloads, sleep):
    manager._mp3_path("track").write_bytes(b"cached audio")
    assert await manager.download_and_cache("track", "https://www.youtube.com/watch?v=track")
    assert downloads.instances == []


async def test_concurrent_failure_is_shared_and_later_request_can_retry(manager, downloads):
    downloads.outcomes = [yt_dlp.utils.DownloadError("Video unavailable"), b"new audio"]
    url = "https://www.youtube.com/watch?v=track"
    results = await asyncio.gather(*(manager.download_and_cache("track", url) for _ in range(4)))
    assert results == [False] * 4
    manager.notifier.notify_ops_exception.assert_awaited_once()
    assert manager.get_cache_stats()["currently_downloading"] == 0
    assert await manager.download_and_cache("track", url)
    assert Path(manager.get("track")).read_bytes() == b"new audio"


async def test_background_request_is_registered_immediately(manager, downloads):
    downloads.outcomes = [b"audio"]
    url = "https://www.youtube.com/watch?v=track"
    await manager.schedule_cache("track", url)
    await manager.schedule_cache("track", url)
    assert manager.get_cache_stats()["downloading_ids"] == ["track"]
    assert await manager.download_and_cache("track", url)
    assert len(downloads.instances) == 1


async def test_cancelled_waiter_does_not_cancel_shared_download(manager, monkeypatch):
    entered = asyncio.Event()
    release = asyncio.Event()

    async def download(*args):
        entered.set()
        await release.wait()
        return True

    monkeypatch.setattr(manager, "_download", download)
    first = asyncio.create_task(manager.download_and_cache("track", "url"))
    await entered.wait()
    worker = manager._downloading["track"]
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    assert not worker.done()
    release.set()
    assert await manager.download_and_cache("track", "url")
    assert worker.result() is True
    assert not manager._downloading


def test_stats_count_only_ready_tracks(manager):
    manager._tmp_path("pending").write_bytes(b"partial")
    manager._mp3_path("empty").touch()
    manager._mp3_path("directory").mkdir()
    manager._mp3_path("finished").write_bytes(b"x" * 1048576)
    stats = manager.get_cache_stats()
    assert stats["total_files"] == 1
    assert stats["total_size_mb"] == 1.0


async def test_unexpected_download_failure_has_safe_diagnostics(manager, downloads, caplog):
    downloads.outcomes = [IndexError("string index out of range https://example.org/?sig=SECRET")]
    assert not await manager.download_and_cache("track", "https://www.youtube.com/watch?v=track")
    assert "IndexError" in caplog.text
    assert "test_audio_cache.py" in caplog.text
    assert "SECRET" not in caplog.text


@pytest.mark.asyncio
async def test_downloader_and_retry_logs_redact_signed_urls(manager, downloads, sleep, caplog):
    signed = "https://cdn.example/audio?signature=SECRET&ip=203.0.113.7"
    downloads.outcomes = [yt_dlp.utils.DownloadError("HTTP Error 403: Forbidden " + signed), b"audio"]
    with caplog.at_level(logging.WARNING):
        assert await manager.download_and_cache("track", "https://www.youtube.com/watch?v=track")
        downloads.instances[0].options["logger"].error(signed)
        downloads.instances[0].options["logger"].warning(signed)
    assert "SECRET" not in caplog.text
    assert "203.0.113.7" not in caplog.text
    assert "403" in caplog.text
