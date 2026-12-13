import asyncio
import threading
import unicodedata
from contextlib import contextmanager
from unittest.mock import Mock

import pytest

from music_bot import Music, YTDLManager, YTDLSource
from src.cache.audio_cache import AudioCacheManager
from src.cache.search import SearchEntry, SearchIndex, normalized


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


@pytest.mark.parametrize("text", [
    "ＢＬＯＣＫ_Ｂ — ＨＥＲ", "달빛\u0301 꿈", "가사 / Lyrics", "ℌ𝕖𝕣 ① Ⅳ",
    "Straße\u200bİ", "한글\ufe0f·🎵", "বাংলা தமிழ் العربية", "\ud800__\x00",
])
def test_normalization_preserves_unicode_alphanumeric_rules(text):
    expected = "".join(char for char in unicodedata.normalize("NFKC", text).casefold() if char.isalnum())
    assert normalized(text) == expected


async def test_exact_search_visits_only_matching_aliases(library, monkeypatch):
    for number in range(80):
        add(library, f"testTrack{number:02}", f"Moon - Dream {number}", "Moon")
    await library.prepare_search()
    monkeypatch.setattr(SearchEntry, "rank", Mock(side_effect=AssertionError("ranked unrelated tracks")))
    assert [entry.video_id for entry in await library.search("Dream 37", exact=True)] == ["testTrack37"]
    assert await library.search("missing song", exact=True) == []


async def test_search_orders_ranks_and_replenishes_deleted_candidates(library):
    add(library, "testTrack01", "Dream (Live)", "Moon")
    add(library, "testTrack02", "X Dream Y", "Moon")
    add(library, "testTrack03", "Dream", "Moon")
    add(library, "testTrack04", "Dream", "Moon")
    assert [entry.video_id for entry in await library.search("Dream", limit=4)] == [
        "testTrack03", "testTrack04", "testTrack01", "testTrack02",
    ]
    library._mp3_path("testTrack03").unlink()
    assert [entry.video_id for entry in await library.search("Dream", limit=2)] == [
        "testTrack04", "testTrack01",
    ]
    assert [entry.video_id for entry in await library.search("Dream", exact=True, limit=2)] == ["testTrack04"]


async def test_metadata_replacement_updates_exact_and_partial_aliases(library):
    add(library, "testTrack01", "Old Sky", "Ocean")
    add(library, "testTrack02", "Old Sky", "River")
    assert len(await library.search("Old Sky", exact=True)) == 2
    library._save_metadata("testTrack01", {"title": "New Moon", "uploader": "별빛"})
    for exact in (False, True):
        assert [entry.video_id for entry in await library.search("Old Sky", exact=exact)] == ["testTrack02"]
        assert [entry.video_id for entry in await library.search("별빛 New Moon", exact=exact)] == ["testTrack01"]
    library._save_metadata("testTrack01", {"title": "", "uploader": "별빛"})
    assert await library.search("New Moon", exact=True) == []
    assert await library.search("별빛 New", exact=False) == []


def test_search_index_keeps_mapping_updates_consistent():
    index = SearchIndex()
    first = SearchEntry.build("testTrack01", {"title": "Sky", "uploader": "River"})
    second = SearchEntry.build("testTrack02", {"title": "Sky", "uploader": "River"})
    index.update({first.video_id: first, second.video_id: second})
    assert dict(index) == {first.video_id: first, second.video_id: second}
    assert list(index.ranked("sky", ["sky"], exact=True)) == [first, second]
    assert index.pop(first.video_id) is first
    assert list(index.ranked("sky", ["sky"], exact=True)) == [second]
    index.clear()
    assert not index
    assert list(index.ranked("sky", ["sky"], exact=True)) == []


@pytest.mark.parametrize("titles", [("",), ("New Moon",), ("", "New Moon")])
async def test_metadata_changes_are_not_overwritten_by_initial_scan(library, monkeypatch, titles):
    add(library, "testTrack01", "Old Sky", "River")
    manager = AudioCacheManager(str(library.cache_dir))
    snapshot_ready, release_scan = threading.Event(), threading.Event()
    scan = manager._scan_index

    def held_scan():
        snapshot = scan()
        snapshot_ready.set()
        assert release_scan.wait(5)
        return snapshot

    monkeypatch.setattr(manager, "_scan_index", held_scan)
    preparing = asyncio.create_task(manager.prepare_search())
    try:
        assert await asyncio.to_thread(snapshot_ready.wait, 5)
        for title in titles:
            manager._save_metadata("testTrack01", {"title": title, "uploader": "River"})
    finally:
        release_scan.set()
    assert await preparing == bool(titles[-1])
    assert await manager.search("Old Sky", exact=True) == []
    assert bool(await manager.search("New Moon", exact=True)) == bool(titles[-1])
