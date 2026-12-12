from contextlib import contextmanager
from unittest.mock import AsyncMock, Mock

import discord
import pytest

from music_bot import FFmpegOptimizer, YTDLManager, YTDLSource
from src.cache.audio_cache import AudioCacheManager


ID = "jNQXAC9IVRw"


class PCMSource(discord.AudioSource):
    def read(self):
        return bytes(3840)


@pytest.fixture
def cache(tmp_path, monkeypatch):
    cache = AudioCacheManager(str(tmp_path))
    monkeypatch.setattr("music_bot.audio_cache_manager", cache)
    return cache


@pytest.mark.parametrize("url", [
    f"https://www.youtube.com/watch?v={ID}&list=RD{ID}",
    f"https://youtu.be/{ID}?si=example",
    f"https://www.youtube.com/shorts/{ID}",
    f"https://music.youtube.com/watch?v={ID}",
])
@pytest.mark.asyncio
async def test_cached_track_skips_ytdlp(cache, monkeypatch, url):
    cache._mp3_path(ID).write_bytes(b"audio")
    cache._save_metadata(ID, {"title": "Track", "duration": 19})
    create_audio = Mock(return_value=PCMSource())
    monkeypatch.setattr(FFmpegOptimizer, "create_audio_source", create_audio)
    get_ytdl = Mock(side_effect=AssertionError("unexpected YouTube lookup"))
    monkeypatch.setattr(YTDLManager, "get_ytdl", get_ytdl)

    [track] = await YTDLSource.from_url(url, stream=True)
    assert track.title == "Track"
    assert track.duration == 19
    assert track.video_url == f"https://www.youtube.com/watch?v={ID}"
    create_audio.assert_not_called()
    assert len(track.read()) == 3840
    create_audio.assert_called_once_with(cache.get(ID), volume=0.5, source_type="local")
    get_ytdl.assert_not_called()


@pytest.mark.asyncio
async def test_legacy_cache_plays_with_invalid_sidecar(cache, monkeypatch):
    cache._mp3_path(ID).write_bytes(b"audio")
    cache._json_path(ID).write_bytes(b"\xff")
    monkeypatch.setattr(FFmpegOptimizer, "create_audio_source", Mock(return_value=PCMSource()))
    [track] = await YTDLSource.from_url(f"https://youtu.be/{ID}", stream=True)
    assert track.video_url.endswith(ID)
    assert track.duration is None


@pytest.fixture
def extractor(monkeypatch):
    extract = Mock()

    @contextmanager
    def use_ytdl(*_args):
        yield Mock(extract_info=extract)

    monkeypatch.setattr(YTDLManager, "get_ytdl", use_ytdl)
    return extract


async def test_queued_track_uses_late_cache_before_first_frame(cache, extractor, monkeypatch):
    url = f"https://www.youtube.com/watch?v={ID}"
    extractor.return_value = {"id": ID, "title": "Queued", "url": "https://example.googlevideo.com/media"}
    create = Mock(return_value=PCMSource())
    monkeypatch.setattr(FFmpegOptimizer, "create_audio_source", create)
    monkeypatch.setattr(cache, "schedule_cache", AsyncMock())
    [track] = await YTDLSource.from_url(url, stream=True)
    create.assert_not_called()
    cache._mp3_path(ID).write_bytes(b"finished")
    assert len(track.read()) == 3840
    create.assert_called_once_with(cache.get(ID), volume=0.5, source_type="local")


async def test_empty_stream_signals_recovery(cache, extractor, monkeypatch):
    url = f"https://www.youtube.com/watch?v={ID}"
    extractor.return_value = {"id": ID, "title": "Unavailable", "url": "https://example.googlevideo.com/media"}
    source = PCMSource()
    source.read = Mock(return_value=b"")
    monkeypatch.setattr(FFmpegOptimizer, "create_audio_source", Mock(return_value=source))
    monkeypatch.setattr(cache, "schedule_cache", AsyncMock())
    [track] = await YTDLSource.from_url(url, stream=True)
    with pytest.raises(discord.ClientException, match="FFmpeg"):
        track.read()


async def test_queued_playlist_skips_extraction_for_local_entries(cache, extractor, monkeypatch):
    cache._mp3_path(ID).write_bytes(b"finished")
    extractor.side_effect = [{"_type": "playlist", "entries": [{"id": ID, "title": "From playlist"}]}, None]
    create = Mock(return_value=PCMSource())
    monkeypatch.setattr(FFmpegOptimizer, "create_audio_source", create)
    [track] = await YTDLSource.from_url("https://www.youtube.com/playlist?list=PLexample", stream=True)
    assert track.title == "From playlist"
    assert extractor.call_count == 1
    track.cleanup()
    create.assert_not_called()


@pytest.mark.parametrize("url", [
    f"https://youtube.com.example/watch?v={ID}",
    f"https://www.youtube.com/playlist?list={ID}",
    f"https://youtu.be/{ID}?list=playlist",
])
def test_non_single_urls_do_not_use_single_track_cache(cache, url):
    cache._mp3_path(ID).write_bytes(b"audio")
    assert YTDLSource._cached_youtube_track(url) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("allow_cache", [True, False])
async def test_cache_miss_or_stream_recovery_keeps_extraction(cache, monkeypatch, allow_cache):
    if not allow_cache:
        cache._mp3_path(ID).write_bytes(b"audio")
    extract = Mock(return_value=None)

    @contextmanager
    def use_ytdl(*_args):
        yield Mock(extract_info=extract)

    monkeypatch.setattr(YTDLManager, "get_ytdl", use_ytdl)
    assert await YTDLSource.from_url(f"https://youtu.be/{ID}", stream=True, allow_cache=allow_cache) == []
    extract.assert_called()
