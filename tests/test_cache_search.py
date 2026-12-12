import asyncio
import unicodedata
from contextlib import contextmanager
from unittest.mock import Mock

import pytest

from music_bot import Music, YTDLManager, YTDLSource
from src.cache.audio_cache import AudioCacheManager


@pytest.fixture
def library(tmp_path, monkeypatch):
    manager = AudioCacheManager(str(tmp_path))
    monkeypatch.setattr("music_bot.audio_cache_manager", manager)
    return manager


def add(library, video_id, title, artist):
    library._mp3_path(video_id).write_bytes(b"audio")
    library._save_metadata(video_id, {"title": title, "uploader": artist})


async def test_existing_cache_title_and_artist_resolve_without_network(library, monkeypatch):
    add(library, "testTrack01", unicodedata.normalize("NFD", "별빛 - 여름 밤 [가사/Lyrics]"), "별빛 - Topic")
    manager = AudioCacheManager(str(library.cache_dir))
    monkeypatch.setattr("music_bot.audio_cache_manager", manager)
    lookup = Mock(side_effect=AssertionError("unnecessary extraction"))
    monkeypatch.setattr(YTDLManager, "get_ytdl", lookup)
    for query in ("여름밤", "별빛 여름 밤", "여름 밤 별빛"):
        [track] = await YTDLSource.from_url(f"ytsearch1:{query}", stream=True)
        assert track.data["id"] == "testTrack01"
    lookup.assert_not_called()


async def test_ambiguous_and_partial_queries_keep_search_fallback(library, monkeypatch):
    add(library, "testTrack01", "Sky", "River")
    add(library, "testTrack02", "Sky", "Ocean")
    extract = Mock(return_value=None)

    @contextmanager
    def get_ytdl(*args):
        yield Mock(extract_info=extract)

    monkeypatch.setattr(YTDLManager, "get_ytdl", get_ytdl)
    for query in ("sKy", "Oc", "unavailable"):
        assert await YTDLSource.from_url(f"ytsearch1:{query}", stream=True) == []
    assert extract.call_count == 3
    [track] = await YTDLSource.from_url("ytsearch1:ocean sky", stream=True)
    assert track.data["id"] == "testTrack02"


async def test_bilingual_and_reversed_credits_preserve_track_versions(library):
    add(library, "testTrack01", "달빛 (Moon) - Dream [가사/Lyrics]", "Lyrics")
    add(library, "testTrack02", "Ocean - Wave (First Album)", "Wave - Topic")
    add(library, "testTrack03", "Moon - Dream (Live)", "Moon")
    for query in ("달빛 드림", "Wave", "Dre"):
        assert not await library.search(query, exact=True)
    for query in ("달빛 Dream", "Moon Dream", "Dream"):
        assert [m.video_id for m in await library.search(query, exact=True)] == ["testTrack01"]
    for query in ("Wave Ocean", "Ocean", "Ocean Wave"):
        assert [m.video_id for m in await library.search(query, exact=True)] == ["testTrack02"]


async def test_autocomplete_returns_canonical_links_and_tracks_changes(library):
    assert await library.prepare_search() == 0
    for number in range(13):
        add(library, f"testTrack{number:02}", "Moon " + "X" * 120, "River")
    choices = await Music.suggest_cached_tracks(None, None, "rIvEr Mo")
    assert len(choices) == 10
    assert all(len(choice.name) <= 100 for choice in choices)
    assert len({choice.name for choice in choices}) == 10
    assert choices[0].value == "https://youtu.be/testTrack00"
    library._mp3_path("testTrack00").unlink()
    assert not any(match.video_id == "testTrack00" for match in await library.search("River"))
    assert await Music.suggest_cached_tracks(None, None, "https://youtu.be/testTrack00") == []
    assert await library.search("!  ") == []


async def test_invalid_and_partial_files_do_not_enter_search(library):
    library._json_path("testTrack01").write_text("{")
    library._mp3_path("testTrack01").write_bytes(b"audio")
    library._tmp_path("testTrack02").write_bytes(b"audio")
    library._json_path("testTrack02").write_text('{"title":"pending"}')
    add(library, "testTrack03", "Valid", "Artist")
    other = AudioCacheManager(str(library.cache_dir))
    assert await asyncio.gather(other.prepare_search(), other.prepare_search()) == [1, 1]
    assert await other.search("pending") == []
