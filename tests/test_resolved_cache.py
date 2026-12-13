"""Use in-memory format hints without trusting arbitrary downloader input."""

import asyncio
import io
import threading
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import requests
import yt_dlp
from urllib3.response import HTTPResponse

from music_bot import Music, YTDLSource
from src.cache.audio_cache import AudioCacheManager, _resolved_audio
from src.media_policy import MediaDL
from src.sources.url_detector import SourceType, URLDetector
from src.utils.ytdl_manager import YTDLManager


ID = "jNQXAC9IVRw"
WATCH = f"https://www.youtube.com/watch?v={ID}"
LIVE = "https://a.googlevideo.com/audio?sig=PRIVATE"
BEST = "https://b.googlevideo.com/audio?sig=PRIVATE"


@pytest.fixture
def result():
    return {
        "extractor_key": "Youtube", "id": ID, "title": "Song", "url": LIVE,
        "webpage_url": WATCH, "thumbnail": "https://i.ytimg.com/image?sig=PRIVATE",
        "description": "not needed in the queue",
        "formats": [
            {"format_id": "140", "protocol": "https", "ext": "m4a",
             "vcodec": "none", "acodec": "aac", "url": LIVE},
            {"format_id": "251", "protocol": "https", "ext": "webm",
             "vcodec": "none", "acodec": "opus", "url": BEST,
             "http_headers": {"Cookie": "PRIVATE", "User-Agent": "player", "Authorization": "PRIVATE"},
             "downloader_options": {"external_downloader": "forbidden"}, "filepath": "untrusted"},
            {"protocol": "https", "vcodec": "h264", "acodec": "aac", "url": LIVE},
        ],
    }


async def test_one_extraction_supplies_independent_playback_and_cache(tmp_path, monkeypatch, result):
    cache = AudioCacheManager(tmp_path)
    monkeypatch.setattr("music_bot.audio_cache_manager", cache)
    extract = Mock(return_value={"_type": "playlist", "entries": [result]})

    @contextmanager
    def extractor(*args):
        yield SimpleNamespace(extract_info=extract)

    monkeypatch.setattr(YTDLManager, "get_ytdl", extractor)
    download = Mock(side_effect=AssertionError("second lookup"))
    monkeypatch.setattr(MediaDL, "download", download)
    received = []

    def process(ydl, info):
        received.append(info.copy())
        info["url"] = "mutated"
        cache._tmp_path(ID).write_bytes(b"complete")

    monkeypatch.setattr(MediaDL, "process_info", process)
    [track] = await YTDLSource.from_url("find a song", stream=True)
    assert await cache.download_and_cache(ID, WATCH)
    assert extract.call_count == 1
    download.assert_not_called()
    [info] = received
    assert info["url"] == BEST and track.original.stream_url == LIVE
    assert info["http_headers"] == {"User-Agent": "player", "Accept-Encoding": "identity"}
    assert "filepath" not in info and "external_downloader" not in info["downloader_options"]
    assert result["formats"][1]["url"] == BEST
    assert "formats" not in track.data and "description" not in track.data
    assert "PRIVATE" not in repr(track.data) + cache._json_path(ID).read_text()
    assert (await cache.search("song", exact=True))[0].video_id == ID


@pytest.mark.parametrize("overrides", [
    {"extractor_key": "Generic"}, {"id": "testTrack02"}, {"url": "https://audio.invalid/file"},
    {"webpage_url": "https://untrusted.invalid/"}, {"section_end": 5}, {"is_live": True},
])
def test_reuse_requires_correct_video_and_complete_extraction(result, overrides):
    assert _resolved_audio(ID, WATCH, {**result, **overrides}) is None


@pytest.mark.parametrize("overrides", [
    {"url": "https://b.googlevideo.com.invalid/a"}, {"url": "http://b.googlevideo.com/a"},
    {"url": "https://user@b.googlevideo.com/a"}, {"url": "file:///invalid"},
    {"fragments": [{}]}, {"manifest_url": LIVE}, {"has_drm": True}, {"section_start": 0},
    {"ext": "../mp3"}, {"http_headers": "malformed"},
])
def test_disallowed_best_format_falls_back_to_canonical_extraction(result, overrides):
    result["formats"][1].update(overrides)
    assert _resolved_audio(ID, WATCH, result) is None


async def test_expired_format_retries_only_with_new_canonical_extraction(tmp_path, monkeypatch, result):
    cache = AudioCacheManager(tmp_path)
    sleep = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", sleep)
    partial = tmp_path / f"{ID}.tmp.webm.part"
    attempts = []

    def process(ydl, info):
        attempts.append(info["url"])
        partial.write_bytes(b"incomplete")
        raise yt_dlp.utils.DownloadError("HTTP Error 403: Forbidden")

    def download(ydl, urls):
        attempts.extend(urls)
        assert not partial.exists()
        cache._tmp_path(ID).write_bytes(b"recovered")
        return 0

    monkeypatch.setattr(MediaDL, "process_info", process)
    monkeypatch.setattr(MediaDL, "download", download)
    assert await cache.download_and_cache(ID, WATCH, result)
    assert attempts == [BEST, WATCH]
    sleep.assert_awaited_once_with(2)
    assert cache._mp3_path(ID).read_bytes() == b"recovered"


async def test_prepared_audio_cannot_redirect_to_metadata_or_unapproved_hosts(tmp_path, monkeypatch, result):
    requests_seen = []

    def redirect(adapter, request, **kwargs):
        requests_seen.append(request.url)
        response = requests.Response()
        response.request = request
        response.url = request.url
        response.status_code = 302
        response.headers["Location"] = WATCH
        response.raw = HTTPResponse(body=io.BytesIO(), preload_content=False)
        return response

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", redirect)
    cache = AudioCacheManager(tmp_path)
    assert not await cache.download_and_cache(ID, WATCH, result)
    assert requests_seen == [BEST]
    assert not list(tmp_path.iterdir())


async def test_youtube_playlist_limit_applies_to_all_playlist_lookups(monkeypatch, tmp_path):
    settings = []

    @contextmanager
    def extractor(manager, options):
        settings.append(options)
        results = [None, {"_type": "playlist", "id": "PLtest"},
                   {"_type": "playlist", "entries": [{"id": ID}]}]
        yield Mock(extract_info=Mock(return_value=results[len(settings) - 1]))

    cache = AudioCacheManager(tmp_path)
    cache._mp3_path(ID).write_bytes(b"complete")
    monkeypatch.setattr("music_bot.audio_cache_manager", cache)
    monkeypatch.setattr(YTDLManager, "get_ytdl", extractor)
    [track] = await YTDLSource.from_url(
        "https://www.youtube.com/playlist?list=PLtest", stream=True, playlist_items_limit=3,
    )
    assert track.data["id"] == ID
    assert [s["playlistend"] for s in settings] == [3, 3, 3]


async def test_cache_info_runs_disk_scan_off_discord_loop(tmp_path, monkeypatch):
    cache = AudioCacheManager(tmp_path)
    monkeypatch.setattr("music_bot.audio_cache_manager", cache)
    owner = threading.get_ident()
    scan = cache.get_cache_stats

    def check_thread():
        assert threading.get_ident() != owner
        return scan()

    monkeypatch.setattr(cache, "get_cache_stats", check_thread)
    interaction = SimpleNamespace(response=AsyncMock(), followup=AsyncMock())
    await Music.cache_info.callback(None, interaction)
    interaction.response.defer.assert_awaited_once_with(ephemeral=True)
    assert interaction.followup.send.await_args.kwargs["ephemeral"]


def test_long_search_still_distinguishes_embedded_urls():
    title = "a" * 6000
    assert URLDetector.detect_source(title)[0] == SourceType.SEARCH_QUERY
    for suffix in ("custom://example.invalid", "//example.invalid", "https://example.invalid"):
        assert URLDetector.detect_source(title + " " + suffix)[0] == SourceType.UNKNOWN
