"""Persist only stable YouTube identifiers and queue presentation data."""

import asyncio
import json
import logging
import os
import re
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path

from .utils.redaction import redact_input


logger = logging.getLogger(__name__)
_VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")


class TrackQueue(asyncio.Queue):
    """Single-loop queue with non-destructive inspection for the UI and disk."""

    def snapshot(self):
        return list(self._queue)

    def first(self):
        return self._queue[0]

    def remove(self, index):
        del self._queue[index]
        self.task_done()


@dataclass(frozen=True)
class SavedTrack:
    video_id: str
    title: str
    volume: float = 0.5
    autoplay: bool = False

    @classmethod
    def from_track(cls, track):
        if isinstance(track, cls):
            return track
        video_id = track.data.get("id")
        if not isinstance(video_id, str) or not _VIDEO_ID.fullmatch(video_id):
            return None
        return cls(video_id, redact_input(track.title, 200), track.volume, bool(track.data.get("autoplay")))

    @classmethod
    def parse(cls, item):
        if not isinstance(item, dict):
            return None
        video_id = item.get("video_id")
        if not isinstance(video_id, str) or not _VIDEO_ID.fullmatch(video_id):
            return None
        volume = item.get("volume")
        if type(volume) not in (int, float) or not 0 <= volume <= 1:
            volume = 0.5
        title = item.get("title")
        return cls(video_id, title[:200] if isinstance(title, str) else video_id,
                   volume, item.get("autoplay") is True)


@dataclass(frozen=True)
class QueueSnapshot:
    tracks: tuple[SavedTrack, ...]
    channel_id: int | None = None
    active: bool = False
    autoplay: bool = True


class QueueStore:
    def __init__(self, directory):
        self.directory = Path(directory)
        self._writes = asyncio.Lock()

    def _path(self, guild_id):
        return self.directory / f"{int(guild_id)}.json"

    def load(self, guild_id):
        try:
            data = json.loads(self._path(guild_id).read_text(encoding="utf-8"))
            if (not isinstance(data, dict) or data.get("version") != 1
                    or data.get("guild_id") != guild_id or not isinstance(data.get("tracks"), list)):
                raise ValueError("unrecognized queue snapshot")
            tracks = tuple(t for item in data["tracks"] if (t := SavedTrack.parse(item)))
            channel = data.get("channel_id")
            return QueueSnapshot(
                tracks, channel if type(channel) is int and channel > 0 else None,
                data.get("active") is True, data.get("autoplay") is not False,
            )
        except FileNotFoundError:
            return QueueSnapshot(())
        except (OSError, ValueError) as error:
            logger.warning("[Queue] Unable to load guild %s (%s)", guild_id, type(error).__name__)
            return QueueSnapshot(())

    def _write(self, guild_id, snapshot):
        path = self._path(guild_id)
        if not snapshot.tracks:
            path.unlink(missing_ok=True)
            return
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        payload = {"version": 1, "guild_id": guild_id, **asdict(snapshot)}
        with tempfile.NamedTemporaryFile("w", dir=self.directory, encoding="utf-8", delete=False) as stream:
            temporary = Path(stream.name)
            try:
                json.dump(payload, stream, ensure_ascii=False, allow_nan=False)
                stream.flush()
                os.fsync(stream.fileno())
                stream.close()
                temporary.replace(path)
            finally:
                temporary.unlink(missing_ok=True)

    async def save(self, guild_id, snapshot):
        async with self._writes:
            # A cancelled command must not let an older file replace /stop.
            writing = asyncio.create_task(asyncio.to_thread(self._write, guild_id, snapshot))
            try:
                await asyncio.shield(writing)
            except asyncio.CancelledError:
                await writing
                raise
