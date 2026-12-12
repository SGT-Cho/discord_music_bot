import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from music_bot import Music, QueuedAudio, YTDLSource
from src.cache.audio_cache import AudioCacheManager
from src.queue_store import QueueSnapshot, QueueStore, SavedTrack


FIRST = "testTrack01"
SECOND = "testTrack02"
THIRD = "testTrack03"


def track(video_id):
    url = "https://example.googlevideo.com/video?signature=NEVER_SAVE"
    return YTDLSource(QueuedAudio(video_id, url), data={
        "id": video_id, "url": url, "title": video_id, "http_headers": {"Authorization": "NEVER_SAVE"},
    })


@pytest.fixture
async def session(tmp_path, monkeypatch):
    library = AudioCacheManager(str(tmp_path / "music"))
    monkeypatch.setattr("music_bot.audio_cache_manager", library)
    for video_id in [FIRST, SECOND, THIRD]:
        library._mp3_path(video_id).write_bytes(b"music")
        library._save_metadata(video_id, {"title": video_id})
    store = QueueStore(tmp_path / "queues")
    channel = SimpleNamespace(id=11, members=[SimpleNamespace(bot=False)], bitrate=128000, name="Voice")
    voice = Mock(channel=channel)
    voice.ws.latency = 0.05
    voice.is_connected.return_value = True
    voice.is_paused.return_value = False
    voice.is_playing.return_value = False
    voice.disconnect = AsyncMock()
    guild = SimpleNamespace(id=1, get_channel=lambda channel_id: channel if channel_id == 11 else None,
                            voice_client=voice)
    bot = SimpleNamespace(get_guild=lambda guild_id: guild, loop=asyncio.get_running_loop())
    interaction = SimpleNamespace(guild=guild, response=AsyncMock(), followup=AsyncMock(),
                                  user=SimpleNamespace(mention="listener", voice=SimpleNamespace(channel=channel)))

    async def connect(**kwargs):
        guild.voice_client = voice
        return voice

    channel.connect = AsyncMock(side_effect=connect)
    players = []

    def player():
        instance = Music(bot, queue_store=store)
        instance.update_nowplaying_ui = AsyncMock()
        players.append(instance)
        return instance

    yield SimpleNamespace(store=store, voice=voice, guild=guild, player=player, channel=channel,
                          interaction=interaction, library=library)
    for instance in players:
        await instance.cog_unload()


async def test_restart_restores_current_and_order_and_ignores_second_ready(session):
    s = session
    player = s.player()
    await player.initialize_guild(1)
    player.autoplay[1] = False
    for video in [FIRST, SECOND, THIRD]:
        player.queue[1].put_nowait(track(video))
    await player.play_next(1)
    player.current[1].volume = 0.65
    await Music.remove.callback(player, s.interaction, 1)
    assert "NEVER_SAVE" not in (s.store.directory / "1.json").read_text()
    assert not s.store.load(2).tracks
    s.guild.voice_client = None
    restarted = s.player()
    await restarted.restore_guild(s.guild)
    await restarted.restore_guild(s.guild)
    s.channel.connect.assert_awaited_once()
    assert restarted.current[1].data["id"] == FIRST
    assert restarted.current[1].volume == 0.65
    assert restarted.queue[1].first().video_id == THIRD
    assert not restarted.autoplay[1]
    await restarted.play_next_after_song(None, 1)
    assert restarted.current[1].data["id"] == THIRD
    assert [item.video_id for item in s.store.load(1).tracks] == [THIRD]
    await restarted.play_next_after_song(None, 1)
    assert s.store.load(1).tracks == ()


@pytest.mark.parametrize("active,listeners", [(True, False), (False, True)])
async def test_dormant_queue_survives_join_until_resume(session, active, listeners):
    s = session
    await s.store.save(1, QueueSnapshot((SavedTrack(FIRST, FIRST),), 11, active, False))
    s.guild.voice_client = None
    s.channel.members = [SimpleNamespace(bot=not listeners)]
    player = s.player()
    await player.restore_guild(s.guild)
    s.channel.connect.assert_not_awaited()
    assert player.queue[1].qsize() == 1
    s.channel.members = [SimpleNamespace(bot=False)]
    await Music.join.callback(player, s.interaction)
    assert player.queue[1].qsize() == 1
    await Music.resume.callback(player, s.interaction)
    assert player.current[1].data["id"] == FIRST
    await Music.stop.callback(player, s.interaction)
    assert not s.store.load(1).tracks
    s.voice.disconnect.assert_awaited_once()


async def test_stop_clears_queue_while_disconnected(session):
    s = session
    await s.store.save(1, QueueSnapshot((SavedTrack(FIRST, FIRST),), 99, True, False))
    s.guild.voice_client = None
    player = s.player()
    await player.restore_guild(s.guild)
    await Music.stop.callback(player, s.interaction)
    s.channel.connect.assert_not_awaited()
    assert not s.store.load(1).tracks


async def test_missing_cache_resolves_only_the_front_and_preserves_on_failure(session, monkeypatch):
    s = session
    await s.store.save(1, QueueSnapshot((SavedTrack(FIRST, FIRST), SavedTrack(SECOND, SECOND)), 11, True, False))
    lookup = AsyncMock(return_value=[])
    monkeypatch.setattr(YTDLSource, "from_url", lookup)
    player = s.player()
    await player.restore_guild(s.guild)
    assert lookup.await_count == 1
    assert player.queue[1].qsize() == 2
    assert len(s.store.load(1).tracks) == 2
    s.voice.play.assert_not_called()


async def test_stop_during_restore_does_not_resurrect_track(session, monkeypatch):
    s = session
    await s.store.save(1, QueueSnapshot((SavedTrack(FIRST, FIRST),), 11, True, False))
    player = s.player()

    async def resolve(*args, **kwargs):
        await Music.stop.callback(player, s.interaction)
        return [track(FIRST)]

    monkeypatch.setattr(YTDLSource, "from_url", resolve)
    await player.restore_guild(s.guild)
    assert not s.store.load(1).tracks
    s.voice.play.assert_not_called()


async def test_paused_and_skipped_track_are_persisted(session):
    s = session
    player = s.player()
    await player.initialize_guild(1)
    player.autoplay[1] = False
    for video in (FIRST, SECOND):
        player.queue[1].put_nowait(track(video))
    await player.play_next(1)
    s.voice.is_playing.return_value = True
    s.voice.pause.side_effect = lambda: setattr(s.voice.is_paused, "return_value", True)
    await Music.pause.callback(player, s.interaction)
    assert not s.store.load(1).active
    await Music.skip.callback(player, s.interaction)
    assert [item.video_id for item in s.store.load(1).tracks] == [SECOND]


async def test_interrupted_write_preserves_previous_snapshot(session, monkeypatch):
    s = session
    original = QueueSnapshot((SavedTrack(FIRST, FIRST),), 11, True, False)
    await s.store.save(1, original)
    monkeypatch.setattr("src.queue_store.os.fsync", Mock(side_effect=OSError("disk error")))
    with pytest.raises(OSError):
        await s.store.save(1, QueueSnapshot((SavedTrack(SECOND, SECOND),)))
    assert s.store.load(1) == original
    assert [path.name for path in s.store.directory.iterdir()] == ["1.json"]


def test_invalid_and_cross_guild_snapshots_are_ignored(session):
    store = session.store
    store.directory.mkdir()
    path = store.directory / "1.json"
    path.write_text("bad JSON")
    assert not store.load(1).tracks
    path.write_text(json.dumps({"version": 1, "guild_id": 2, "tracks": [{"video_id": FIRST}]}))
    assert not store.load(1).tracks
    path.write_text(json.dumps({"version": 1, "guild_id": 1, "tracks": [
        {"video_id": "../../other"}, None, {"video_id": FIRST},
    ]}))
    assert [item.video_id for item in store.load(1).tracks] == [FIRST]


async def test_disconnect_keeps_interrupted_song_without_joining_another_channel(session):
    s = session
    player = s.player()
    await player.initialize_guild(1)
    player.autoplay[1] = False
    player.current[1] = track(FIRST)
    player.is_playing[1] = True
    player.queue[1].put_nowait(track(SECOND))
    s.guild.voice_client = None
    s.channel.members = []
    await player.handle_voice_disconnect(1, s.channel.id)
    s.channel.connect.assert_not_awaited()
    assert [entry.video_id for entry in s.store.load(1).tracks] == [FIRST, SECOND]
    s.channel.members = [SimpleNamespace(bot=False)]
    await player.handle_voice_disconnect(1, s.channel.id)
    s.channel.connect.assert_awaited_once()
    assert player.current[1].data["id"] == FIRST
    assert [item.title for item in player.queue[1].snapshot()] == [SECOND]


async def test_connection_failure_keeps_queue_for_manual_resume(session):
    s = session
    saved = QueueSnapshot((SavedTrack(FIRST, FIRST),), 11, True, False)
    await s.store.save(1, saved)
    s.guild.voice_client = None
    s.channel.connect.side_effect = TimeoutError()
    player = s.player()
    await player.restore_guild(s.guild)
    assert player.queue[1].first() == saved.tracks[0]
    assert s.store.load(1) == saved


async def test_stop_during_voice_connection_closes_late_join(session):
    s = session
    await s.store.save(1, QueueSnapshot((SavedTrack(FIRST, FIRST),), 11, True, False))
    player = s.player()
    s.guild.voice_client = None

    async def late_join(**kwargs):
        await Music.stop.callback(player, s.interaction)
        s.guild.voice_client = s.voice
        return s.voice

    s.channel.connect.side_effect = late_join
    await player.restore_guild(s.guild)
    s.voice.disconnect.assert_awaited_once()
    s.voice.play.assert_not_called()
    assert not s.store.load(1).tracks
