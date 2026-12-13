import asyncio
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import discord

from music_bot import FFmpegOptimizer, Music, YTDLManager, YTDLSource
from src.cache.audio_cache import AudioCacheManager


FIRST = "jNQXAC9IVRw"
SECOND = "testTrack02"
THIRD = "testTrack03"


@pytest.fixture
def setup_mix(tmp_path, monkeypatch):
    cache = AudioCacheManager(str(tmp_path))
    monkeypatch.setattr("music_bot.audio_cache_manager", cache)
    extract = Mock()

    @contextmanager
    def manager(*args):
        yield SimpleNamespace(extract_info=extract)

    monkeypatch.setattr(YTDLManager, "get_ytdl", manager)
    create = Mock(side_effect=AssertionError("opened FFmpeg before playback"))
    monkeypatch.setattr(FFmpegOptimizer, "create_audio_source", create)
    return cache, extract, create


async def test_mix_skips_duplicates_before_detail_and_reuses_cached_track(setup_mix):
    cache, extract, create = setup_mix
    cache._mp3_path(SECOND).write_bytes(b"mp3")
    extract.return_value = {"entries": [
        {"id": FIRST}, None, {"id": "PLinvalid"}, {"id": SECOND, "title": "Cached"},
    ]}
    [track] = await YTDLSource.from_mix_url(
        YTDLSource.get_youtube_mix_link(FIRST), stream=True, playliststart=3,
        max_candidates=5, exclude_ids={FIRST},
    )
    assert track.data["id"] == SECOND
    assert track.title == "Cached"
    assert track.data["mix_index"] == 6
    assert extract.call_count == 1
    create.assert_not_called()


async def test_mix_recovers_after_bad_detail_without_repeating_selection(setup_mix):
    cache, extract, create = setup_mix
    cache._mp3_path(THIRD).write_bytes(b"mp3")
    extract.side_effect = [
        {"entries": [{"id": FIRST}, {"id": SECOND}, {"id": SECOND}, {"id": THIRD}]},
        IndexError("string index out of range"),
    ]
    [track] = await YTDLSource.from_mix_url(
        YTDLSource.get_youtube_mix_link(FIRST), stream=True, max_candidates=4, exclude_ids={FIRST},
    )
    assert track.data["id"] == THIRD
    assert extract.call_count == 2
    create.assert_not_called()


async def test_search_reuses_resolved_audio_without_second_extraction(setup_mix, monkeypatch):
    cache, extract, create = setup_mix
    monkeypatch.setattr(cache, "schedule_cache", AsyncMock())
    resolved = {"id": FIRST, "title": "Search result", "url": "https://media.googlevideo.com/audio",
                "http_headers": {"User-Agent": "test"}}
    extract.side_effect = [{"_type": "playlist", "entries": [resolved]}, resolved]
    [track] = await YTDLSource.from_url("a new song", stream=True)
    assert track.data["id"] == FIRST
    assert track.original.stream_url == resolved["url"]
    assert track.original.headers == resolved["http_headers"]
    assert extract.call_args_list[0].args == ("ytsearch1:a new song",)
    assert extract.call_count == 1
    cache.schedule_cache.assert_awaited_once()
    create.assert_not_called()


async def test_resolved_duplicate_entries_keep_independent_audio_state(setup_mix, monkeypatch):
    cache, extract, create = setup_mix
    monkeypatch.setattr(cache, "schedule_cache", AsyncMock())
    resolved = {"id": SECOND, "title": "Repeat", "url": "https://media.googlevideo.com/audio"}
    extract.side_effect = [{"_type": "playlist", "entries": [resolved, resolved]}, resolved, resolved]
    tracks = await YTDLSource.from_url("https://www.youtube.com/playlist?list=PLexample", stream=True)
    assert [track.data["id"] for track in tracks] == [SECOND, SECOND]
    tracks[0].data["autoplay"] = True
    tracks[0].volume = 0.1
    tracks[0].cleanup()
    assert tracks[1].data.get("autoplay") is None
    assert tracks[1].volume == 0.5
    assert tracks[1].original.closed is False
    assert "autoplay" not in resolved
    assert extract.call_count == 1
    create.assert_not_called()


async def test_flat_entry_still_resolves_only_its_canonical_video(setup_mix, monkeypatch):
    cache, extract, create = setup_mix
    monkeypatch.setattr(cache, "schedule_cache", AsyncMock())
    extract.side_effect = [
        {"_type": "playlist", "entries": [{"id": SECOND, "url": "https://untrusted.example/audio"}]},
        {"id": SECOND, "url": "https://media.googlevideo.com/audio"},
    ]
    [track] = await YTDLSource.from_url("https://www.youtube.com/playlist?list=PLexample", stream=True)
    assert track.data["id"] == SECOND
    assert extract.call_count == 2
    assert extract.call_args.args == (f"https://www.youtube.com/watch?v={SECOND}",)
    create.assert_not_called()


@pytest.mark.parametrize("video_id", ["../invalid", "short", "ＰＬ１２３４５６７８９", None])
async def test_resolved_audio_with_invalid_id_never_reaches_cache(setup_mix, monkeypatch, video_id):
    cache, extract, create = setup_mix
    schedule = AsyncMock()
    monkeypatch.setattr(cache, "schedule_cache", schedule)
    extract.return_value = {"_type": "playlist", "entries": [
        {"id": video_id, "url": "https://media.googlevideo.com/audio"},
    ]}
    assert not await YTDLSource.from_url("a new song", stream=True)
    assert extract.call_count == 1
    schedule.assert_not_awaited()
    create.assert_not_called()


async def test_resolved_search_prefers_cache_unless_recovering(setup_mix, monkeypatch):
    cache, extract, create = setup_mix
    cache._mp3_path(FIRST).write_bytes(b"audio")
    schedule = AsyncMock()
    monkeypatch.setattr(cache, "schedule_cache", schedule)
    resolved = {"id": FIRST, "url": "https://media.googlevideo.com/audio?sig=private"}
    extract.return_value = {"_type": "playlist", "entries": [resolved]}
    [cached] = await YTDLSource.from_url("an uncached search phrase", stream=True)
    assert cached.original.video_id == FIRST
    assert cached.original.stream_url is None
    [recovered] = await YTDLSource.from_url("an uncached search phrase", stream=True, allow_cache=False)
    assert recovered.original.video_id is None
    assert recovered.original.stream_url == resolved["url"]
    assert extract.call_count == 2
    schedule.assert_not_awaited()
    create.assert_not_called()


@pytest.fixture
async def music():
    voice = Mock()
    voice.channel.bitrate = 128000
    voice.ws.latency = 0.01
    guild = SimpleNamespace(id=1, voice_client=voice)
    bot = SimpleNamespace(get_guild=lambda _: guild, loop=asyncio.get_running_loop())
    player = Music(bot)
    await player.reset_state(1)
    player.update_nowplaying_ui = AsyncMock()
    player.reference_track[1] = SimpleNamespace(video_url=f"https://youtu.be/{FIRST}")
    yield player, voice
    await player.cog_unload()


async def test_prefetch_is_shared_and_cancelled_on_reset(music, monkeypatch):
    player, voice = music
    entered = asyncio.Event()
    blocked = asyncio.Event()

    async def fetch(*args, **kwargs):
        entered.set()
        await blocked.wait()
        return [Mock()]

    fetch = AsyncMock(side_effect=fetch)
    monkeypatch.setattr(YTDLSource, "from_mix_url", fetch)
    player._start_prefetch(1)
    await entered.wait()
    advance = asyncio.create_task(player.play_next(1))
    await asyncio.sleep(0)
    await player.reset_state(1)
    blocked.set()
    await advance
    assert fetch.await_count == 1
    voice.play.assert_not_called()
    assert player.current[1] is None
    assert not player.is_playing[1]


async def test_prefetch_starts_while_queue_save_is_waiting(music, monkeypatch):
    player, voice = music
    first = queued_track(FIRST)
    player.queue[1].put_nowait(first)
    saving = asyncio.Event()
    saved = asyncio.Event()
    fetching = asyncio.Event()
    fetched = asyncio.Event()

    async def save(guild_id):
        saving.set()
        await saved.wait()

    async def fetch(*args, **kwargs):
        fetching.set()
        await fetched.wait()
        return []

    monkeypatch.setattr(player, "_save_queue", save)
    monkeypatch.setattr(YTDLSource, "from_mix_url", AsyncMock(side_effect=fetch))
    advance = asyncio.create_task(player.play_next(1))
    try:
        await saving.wait()
        await asyncio.sleep(0)
        assert player.current[1] is first
        assert fetching.is_set()
        assert not advance.done()
        assert not player.update_nowplaying_ui.await_count
    finally:
        saved.set()
        fetched.set()
        await advance


@pytest.mark.parametrize("action", ["reset", "off"])
async def test_early_prefetch_can_be_cancelled_during_save(music, monkeypatch, action):
    player, voice = music
    player.queue[1].put_nowait(queued_track(FIRST))
    saving = asyncio.Event()
    saved = asyncio.Event()
    fetching = asyncio.Event()
    cancelled = asyncio.Event()

    async def save(guild_id):
        if not saving.is_set():
            saving.set()
            await saved.wait()

    async def fetch(*args, **kwargs):
        fetching.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    monkeypatch.setattr(player, "_save_queue", save)
    monkeypatch.setattr(YTDLSource, "from_mix_url", AsyncMock(side_effect=fetch))
    advance = asyncio.create_task(player.play_next(1))
    try:
        await asyncio.wait_for(fetching.wait(), 1)
        if action == "reset":
            await player.reset_state(1)
        else:
            interaction = SimpleNamespace(guild=player.bot.get_guild(1), response=AsyncMock(), followup=AsyncMock())
            await Music.autoplay_toggle.callback(player, interaction, "off")
        await asyncio.wait_for(cancelled.wait(), 1)
        assert 1 not in player._prefetch_tasks
    finally:
        saved.set()
        await advance
    assert voice.play.call_count == 1


async def test_skip_uses_early_prefetch_while_previous_save_is_waiting(music, monkeypatch):
    player, voice = music
    first, second = queued_track(FIRST), queued_track(SECOND)
    second.data["mix_index"] = 2
    player.queue[1].put_nowait(first)
    saving = asyncio.Event()
    saved = asyncio.Event()
    fetched = asyncio.Event()

    async def save(guild_id):
        if not saving.is_set():
            saving.set()
            await saved.wait()

    async def fetch(*args, **kwargs):
        fetched.set()
        return [second]

    monkeypatch.setattr(player, "_save_queue", save)
    monkeypatch.setattr(YTDLSource, "from_mix_url", AsyncMock(side_effect=fetch))
    advance = asyncio.create_task(player.play_next(1))
    try:
        await asyncio.wait_for(fetched.wait(), 1)
        interaction = SimpleNamespace(guild=player.bot.get_guild(1), response=AsyncMock(), followup=AsyncMock(),
                                      user=SimpleNamespace(mention="user"))
        await Music.skip.callback(player, interaction)
        await player.play_next_after_song(None, 1, expected=first, voice=voice)
        assert player.current[1] is second
    finally:
        saved.set()
        await advance
    assert player.current[1] is second
    assert voice.play.call_count == 2


def queued_track(video_id):
    return YTDLSource(discord.AudioSource(), data={"id": video_id, "title": video_id})


async def test_audio_thread_callback_advances_once_and_ignores_old_session(music):
    player, voice = music
    player.autoplay[1] = False
    first, second = queued_track(FIRST), queued_track(SECOND)
    await player.queue[1].put(first)
    await player.queue[1].put(second)
    started = asyncio.Event()

    def play(track, **kwargs):
        if track is second:
            started.set()

    voice.play.side_effect = play
    await player.play_next(1)
    after = voice.play.call_args.kwargs["after"]
    await asyncio.to_thread(after, None)
    await asyncio.wait_for(started.wait(), 1)
    assert player.current[1] is second
    await asyncio.to_thread(after, None)
    await asyncio.sleep(0)
    assert player.current[1] is second
    assert voice.play.call_count == 2


async def test_stop_during_recovery_never_restarts_playback(music, monkeypatch):
    player, voice = music
    player.current[1] = queued_track(FIRST)
    player.is_playing[1] = True

    async def slow_recovery(*args, **kwargs):
        await player.reset_state(1)
        return [queued_track(FIRST)]

    monkeypatch.setattr(YTDLSource, "from_url", slow_recovery)
    await player.play_next_after_song(discord.ClientException("FFmpeg failure"), 1)
    voice.play.assert_not_called()
    assert player.current[1] is None


async def test_late_cache_recovers_failed_network_before_next_track(music, setup_mix, monkeypatch):
    player, voice = music
    cache, extract, _ = setup_mix
    player.autoplay[1] = False
    player.current[1] = await YTDLSource._stream_track(
        {"id": FIRST, "url": "https://example.googlevideo.com/media"}, "url", allow_cache=False,
    )
    player.current[1].volume = 0.75
    player.is_playing[1] = True
    await player.queue[1].put(queued_track(SECOND))
    cache._mp3_path(FIRST).write_bytes(b"now ready")
    remote = AsyncMock(return_value=[])
    monkeypatch.setattr(YTDLSource, "from_url", remote)
    await player.play_next_after_song(discord.ClientException("FFmpeg returned no audio frames"), 1)
    remote.assert_not_awaited()
    assert player.current[1].data["id"] == FIRST
    assert player.current[1].volume == 0.75
    assert voice.play.call_args.kwargs["bitrate"] == 128
    assert player.queue[1].qsize() == 1


@pytest.mark.parametrize("remote_available", [True, False])
async def test_cache_finishing_during_recovery_supersedes_new_network_attempt(
        music, setup_mix, monkeypatch, remote_available):
    player, voice = music
    cache, _, create = setup_mix
    player.autoplay[1] = False
    original = await YTDLSource._stream_track(
        {"id": FIRST, "url": "https://media.googlevideo.com/expired"}, "url", allow_cache=False,
    )
    player.current[1] = original
    original.volume = 0.75
    player.queue[1].put_nowait(queued_track(SECOND))

    async def refresh(url, **options):
        assert not options["allow_cache"]
        cache._mp3_path(FIRST).write_bytes(b"completed while refreshing")
        if not remote_available:
            return []
        return [await YTDLSource._stream_track(
            {"id": FIRST, "url": "https://media.googlevideo.com/new"}, url, allow_cache=False,
        )]

    monkeypatch.setattr(YTDLSource, "from_url", refresh)
    await player.play_next_after_song(discord.ClientException("HTTP 403"), 1, expected=original, voice=voice)
    replacement = player.current[1]
    assert replacement.data["id"] == FIRST
    assert replacement.original.video_id == FIRST
    assert replacement.original.stream_url is None
    assert replacement.volume == 0.75 and player.queue[1].qsize() == 1
    voice.play.assert_called_once()
    create.assert_not_called()


async def test_mix_advances_beyond_duplicate_page_and_remembers_position(music, setup_mix):
    player, voice = music
    cache, extract, _ = setup_mix
    cache._mp3_path(SECOND).write_bytes(b"finished")
    extract.side_effect = [
        {"entries": [{"id": FIRST}] * 5},
        {"entries": [{"id": FIRST}, {"id": SECOND}]},
    ]
    [track] = await player._start_prefetch(1)
    assert track.data["mix_index"] == 8
    assert extract.call_count == 2
    assert player._start_prefetch(1).result() == [track]
    voice.play.assert_not_called()


async def test_intentional_skip_does_not_retry_a_failed_first_read(music, monkeypatch):
    player, voice = music
    player.autoplay[1] = False
    first = queued_track(FIRST)
    second = queued_track(SECOND)
    player.current[1] = first
    player.is_playing[1] = True
    await player.queue[1].put(second)
    interaction = SimpleNamespace(guild=player.bot.get_guild(1), response=AsyncMock(),
                                  followup=AsyncMock(), user=SimpleNamespace(mention="user"))
    recovery = AsyncMock()
    monkeypatch.setattr(player, "_recover_track", recovery)
    await Music.skip.callback(player, interaction)
    await player.play_next_after_song(discord.ClientException("FFmpeg returned no audio frames"), 1)
    recovery.assert_not_called()
    assert player.current[1] is second
    voice.stop.assert_called_once()


async def test_recovery_bypasses_broken_local_file_and_preserves_playback(music, monkeypatch):
    player, voice = music
    player.autoplay[1] = False
    first = queued_track(FIRST)
    first.original.playing_file = True
    first.data["autoplay"] = True
    player.current[1] = first
    voice.channel.bitrate = 256000
    replacement = queued_track(FIRST)
    lookup = AsyncMock(return_value=[replacement])
    monkeypatch.setattr(YTDLSource, "from_url", lookup)
    await player.play_next_after_song(discord.ClientException("FFmpeg returned no audio frames"), 1)
    assert lookup.await_args.kwargs["allow_cache"] is False
    assert player.current[1] is replacement
    assert replacement.data["autoplay"] is True
    assert voice.play.call_args.kwargs["bitrate"] == 256
    assert replacement._recovery_attempts == 1


async def test_failed_local_file_is_not_reused_by_subsequent_stream_recovery(music, setup_mix, monkeypatch):
    player, _ = music
    cache, _, _ = setup_mix
    cache._mp3_path(FIRST).write_bytes(b"broken")
    failed = YTDLSource._cached_track(FIRST)
    failed.original.playing_file = True
    refreshed = queued_track(FIRST)
    lookup = AsyncMock(side_effect=[[refreshed], []])
    monkeypatch.setattr(YTDLSource, "from_url", lookup)
    assert await player._recover_track(failed) is refreshed
    assert await player._recover_track(refreshed) is None
    assert lookup.await_count == 2
