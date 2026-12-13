import asyncio
import threading
from unittest.mock import Mock

import pytest

from src.media_policy import MediaDL
from src.sources.source_resolver import SourceResolver
from src.utils.ytdl_manager import YTDLManager


def test_unused_extractor_does_not_create_transport_during_cleanup(monkeypatch):
    build = Mock(side_effect=AssertionError("cleanup must not initialize networking"))
    monkeypatch.setattr(MediaDL, "build_request_director", build)
    manager = YTDLManager()
    with manager.get_ytdl({"quiet": True}) as ydl:
        assert "_request_director" not in ydl.__dict__
    build.assert_not_called()
    assert "_request_director" not in ydl.__dict__
    assert manager.get_stats() == {
        "active": 0, "total_created": 1, "total_closed": 1, "leaked": 0,
    }


@pytest.mark.parametrize("fail_extraction", [False, True])
def test_transport_is_closed_once_without_replacement(monkeypatch, fail_extraction):
    build = Mock(wraps=MediaDL.build_request_director)
    monkeypatch.setattr(
        MediaDL, "build_request_director", lambda self, *args, **kwargs: build(self, *args, **kwargs),
    )
    manager = YTDLManager()
    try:
        with manager.get_ytdl({"quiet": True}) as ydl:
            director = ydl._request_director
            close = Mock(wraps=director.close)
            monkeypatch.setattr(director, "close", close)
            if fail_extraction:
                raise RuntimeError("extraction failed")
    except RuntimeError:
        assert fail_extraction
    close.assert_called_once_with()
    assert build.call_count == 1
    assert "_request_director" not in ydl.__dict__
    assert manager.get_stats()["active"] == 0


async def test_soundcloud_cancel_keeps_extractor_open_until_worker_finishes(monkeypatch):
    started = threading.Event()
    release = threading.Event()
    closed = threading.Event()
    calls = []
    state = {"extracting": False}
    manager = YTDLManager()
    loop_thread = threading.get_ident()

    class Extractor:
        def __init__(self, options):
            calls.append(("init", threading.get_ident()))

        def extract_info(self, url, download):
            calls.append(("extract", threading.get_ident()))
            state["extracting"] = True
            started.set()
            try:
                assert release.wait(5)
                return {"title": "Track", "uploader": "Artist"}
            finally:
                state["extracting"] = False

        def close(self):
            calls.append(("close", threading.get_ident(), state["extracting"]))
            closed.set()

    monkeypatch.setattr("src.utils.ytdl_manager.MediaDL", Extractor)
    monkeypatch.setattr(YTDLManager, "get_instance", classmethod(lambda cls: manager))
    resolver = SourceResolver()
    task = asyncio.create_task(resolver.resolve_to_youtube("https://soundcloud.com/artist/track"))
    try:
        assert await asyncio.to_thread(started.wait, 3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not closed.is_set()
        assert manager.get_stats()["active"] == 1
    finally:
        release.set()
        await asyncio.to_thread(closed.wait, 3)
        if not task.done():
            await task
    assert [(call[0], call[1] == loop_thread) for call in calls] == [
        ("init", False), ("extract", False), ("close", False),
    ]
    assert calls[-1][2] is False
    assert manager.get_stats()["active"] == 0
    assert manager.get_stats()["total_closed"] == 1


async def test_soundcloud_limits_actual_playlist_processing_to_twenty(monkeypatch):
    consumed = []
    manager = YTDLManager()

    def entries():
        for index in range(1000):
            consumed.append(index)
            yield {
                "_type": "url", "ie_key": "Soundcloud", "id": str(index),
                "url": f"https://soundcloud.com/artist/track-{index}",
                "title": f"Track {index}", "uploader": "Artist",
            }

    class PlaylistExtractor(MediaDL):
        def extract_info(self, url, download):
            return self.process_ie_result({
                "_type": "playlist", "id": "test", "title": "Playlist",
                "extractor": "soundcloud", "extractor_key": "Soundcloud", "entries": entries(),
            }, download=False)

    monkeypatch.setattr("src.utils.ytdl_manager.MediaDL", PlaylistExtractor)
    monkeypatch.setattr(YTDLManager, "get_instance", classmethod(lambda cls: manager))
    queries = await SourceResolver().resolve_to_youtube("https://soundcloud.com/artist/sets/playlist")
    assert queries == [f"ytsearch1:Artist - Track {index}" for index in range(20)]
    assert consumed == list(range(20))
    assert manager.get_stats()["active"] == 0


async def test_soundcloud_consumes_lazy_entries_within_worker_context(monkeypatch):
    calls = []
    state = {"closed": False}
    loop_thread = threading.get_ident()
    manager = YTDLManager()

    class Extractor:
        def __init__(self, options):
            pass

        def extract_info(self, url, download):
            def entries():
                for index in range(50):
                    assert not state["closed"]
                    calls.append((index, threading.get_ident()))
                    yield {"title": f"Track {index}"}
            return {"_type": "playlist", "entries": entries()}

        def close(self):
            state["closed"] = True

    monkeypatch.setattr("src.utils.ytdl_manager.MediaDL", Extractor)
    monkeypatch.setattr(YTDLManager, "get_instance", classmethod(lambda cls: manager))
    queries = await SourceResolver().resolve_to_youtube("https://soundcloud.com/artist/sets/playlist")
    assert queries == [f"ytsearch1:Track {index}" for index in range(20)]
    assert len(calls) == 20
    assert all(thread != loop_thread for _, thread in calls)
    assert state["closed"]
