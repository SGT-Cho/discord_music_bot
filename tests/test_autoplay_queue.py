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
