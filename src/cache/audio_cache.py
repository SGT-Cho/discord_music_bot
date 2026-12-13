import asyncio
import json
import logging
import math
import os
import re
import stat
import traceback
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import yt_dlp

from .search import SearchEntry, SearchIndex, normalized
from ..media_policy import MediaDL, is_stream_url, stream_headers
from ..utils.redaction import redact_input
from ..i18n import t

logger = logging.getLogger(__name__)


def _resolved_audio(video_id, webpage_url, metadata):
    """Reuse a resolved YouTube audio format only for its original video."""
    if (not isinstance(video_id, str) or not isinstance(metadata, dict) or metadata.get("extractor_key") != "Youtube"
            or metadata.get("id") != video_id or not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id)
            or webpage_url != f"https://www.youtube.com/watch?v={video_id}"
            or metadata.get("webpage_url") != webpage_url or metadata.get("is_live")
            or not is_stream_url(metadata.get("url")) or not isinstance(metadata.get("formats"), list)
            or metadata.get("requested_formats") or metadata.get("fragments")
            or metadata.get("section_start") is not None or metadata.get("section_end") is not None):
        return None

    # yt-dlp orders formats from least to most preferred. Match the cache's
    # bestaudio[protocol=https] choice, which can differ from the live player.
    for fmt in reversed(metadata["formats"]):
        if (not isinstance(fmt, dict) or fmt.get("protocol") != "https"
                or fmt.get("vcodec") != "none" or fmt.get("acodec") in (None, "none")):
            continue
        headers = fmt.get("http_headers") or metadata.get("http_headers") or {}
        if (not isinstance(headers, Mapping) or fmt.get("requested_formats")
                or fmt.get("ext") not in ("webm", "m4a") or not is_stream_url(fmt.get("url"))
                or fmt.get("has_drm") or fmt.get("fragments") or fmt.get("manifest_url")
                or fmt.get("section_start") is not None or fmt.get("section_end") is not None):
            return None
        # No extractor hooks, filenames, cookies or external download options.
        # process_info mutates its argument, so use an independent small dict.
        return {
            "id": video_id, "title": metadata.get("title") or video_id, "webpage_url": webpage_url,
            "url": fmt["url"], "ext": fmt["ext"], "protocol": "https",
            "vcodec": "none", "acodec": fmt["acodec"], "format_id": fmt.get("format_id"),
            "http_headers": stream_headers(headers),
            "downloader_options": {"http_chunk_size": 10 * 1024 * 1024},
        }
    return None


class _DownloadLogger:
    """Keep yt-dlp's own errors from exposing signed media URLs."""

    def debug(self, message):
        pass

    def warning(self, message):
        logger.warning("[Cache yt-dlp] %s", redact_input(message))

    def error(self, message):
        logger.warning("[Cache yt-dlp] %s", redact_input(message))


class AudioCacheManager:
    """Audio file cache manager - downloads YouTube audio as MP3 into a local cache"""

    def __init__(self, cache_dir: Optional[str] = None):
        configured_cache_dir = cache_dir or os.getenv("AUDIO_CACHE_DIR")
        default_cache_dir = Path(__file__).resolve().parents[2] / "cache" / "audio"
        self.cache_dir = Path(configured_cache_dir or default_cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self._downloading: dict[str, asyncio.Task[bool]] = {}
        # Each download can launch FFmpeg. Leave executor threads and CPU
        # available for the next track's extraction and live audio decoding.
        self._download_slots = asyncio.Semaphore(2)
        self._index = SearchIndex()
        self._index_removed: set[str] = set()
        self._indexed = False
        self._index_lock = asyncio.Lock()
        # Set by the Music cog once the bot is connected. Cache downloads run
        # in the background, so without this their failures are invisible.
        self.notifier = None
        logger.info(f"[Cache] AudioCacheManager initialized: {self.cache_dir}")

    def attach_notifier(self, notifier) -> None:
        """Route cache failures to the operational notification channel."""
        self.notifier = notifier

    async def _report_failure(self, video_id: str, error: Optional[BaseException] = None):
        """Send a cache failure to the ops channel, if one is configured."""
        if self.notifier is None:
            return
        try:
            body = t("notify_ops_cache_body", video_id=video_id)
            if error is not None:
                await self.notifier.notify_ops_exception(
                    kind="cache_failed",
                    title=t("notify_ops_cache_title"),
                    context=body,
                    error=error,
                )
            else:
                await self.notifier.notify_ops(
                    kind="cache_failed",
                    title=t("notify_ops_cache_title"),
                    message=body,
                )
        except Exception as e:  # notification must never break the caller
            logger.warning("[Cache] Failed to report cache failure: %s", redact_input(e))

    def _mp3_path(self, video_id: str) -> Path:
        return self.cache_dir / f"{video_id}.mp3"

    def _json_path(self, video_id: str) -> Path:
        return self.cache_dir / f"{video_id}.json"

    def _tmp_path(self, video_id: str) -> Path:
        return self.cache_dir / f"{video_id}.tmp.mp3"

    def _cleanup_temp_files(self, video_id: str):
        for path in self.cache_dir.glob(f"{video_id}.tmp.*"):
            try:
                path.unlink()
            except OSError:
                pass

    def is_cached(self, video_id: str) -> bool:
        """Check that the cached MP3 file exists and is larger than 0 bytes"""
        if not isinstance(video_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", video_id):
            return False
        try:
            info = self._mp3_path(video_id).lstat()
        except OSError:
            return False
        return stat.S_ISREG(info.st_mode) and info.st_size > 0

    def get(self, video_id: str) -> Optional[str]:
        """Return the cached file path, or None if not cached"""
        if self.is_cached(video_id):
            return str(self._mp3_path(video_id))
        return None

    def get_track(self, video_id: str) -> Optional[tuple[str, dict]]:
        """Load a cached track even if the optional metadata sidecar is missing."""
        path = self.get(video_id)
        if path is None:
            return None

        try:
            sidecar = json.loads(self._json_path(video_id).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            sidecar = {}
        if not isinstance(sidecar, dict):
            sidecar = {}

        url = f"https://www.youtube.com/watch?v={video_id}"
        data = {"id": video_id, "webpage_url": url, "original_url": url, "url": path}
        for field in ("title", "uploader", "thumbnail"):
            value = sidecar.get(field)
            if isinstance(value, str) and value.strip():
                data[field] = value
        duration = sidecar.get("duration")
        if type(duration) in (int, float) and 0 < duration < math.inf:
            data["duration"] = duration
        return path, data

    def _scan_index(self):
        entries = SearchIndex()
        for path in self.cache_dir.glob("*.json"):
            track = self.get_track(path.stem)
            if track and (entry := SearchEntry.build(path.stem, track[1])):
                entries[path.stem] = entry
        return entries

    async def prepare_search(self):
        if not self._indexed:
            async with self._index_lock:
                if not self._indexed:
                    entries = await asyncio.to_thread(self._scan_index)
                    # A download may have completed during the initial scan.
                    entries.update(self._index)
                    # Metadata can also be invalidated while the worker reads it.
                    for video_id in self._index_removed:
                        entries.pop(video_id, None)
                    self._index_removed.clear()
                    self._index = entries
                    self._indexed = True
        return len(self._index)

    async def search(self, text: str, *, exact=False, limit=10) -> list[SearchEntry]:
        query = normalized(text)
        if not query or limit < 1:
            return []
        await self.prepare_search()
        words = [word for part in text.split() if (word := normalized(part))]
        results = []
        for entry in self._index.ranked(query, words, exact=exact):
            if self.is_cached(entry.video_id):
                results.append(entry)
                if len(results) == limit:
                    break
        return results

    def _start_download(self, video_id, webpage_url, metadata) -> asyncio.Task[bool]:
        # Register before yielding to the event loop. All waiters, including
        # background prefetches, share a single bounded retry budget.
        task = self._downloading.get(video_id)
        if task is None or task.done():
            audio = _resolved_audio(video_id, webpage_url, metadata)
            # Avoid keeping every available format and thumbnail alive while
            # a background download is waiting for its slot.
            fields = ("title", "uploader", "channel", "duration")
            sidecar = {k: metadata[k] for k in fields if k in metadata} if isinstance(metadata, dict) else None
            task = asyncio.create_task(self._download(video_id, audio, sidecar))
            self._downloading[video_id] = task
            task.add_done_callback(lambda done: self._forget_download(video_id, done))
        return task

    async def _download_attempt(self, video_id, download):
        async with self._download_slots:
            if self.is_cached(video_id):
                return False
            worker = asyncio.get_running_loop().run_in_executor(None, download)
            try:
                await asyncio.shield(worker)
            except asyncio.CancelledError:
                # An executor thread keeps writing after cancellation. Retain
                # the slot and ID until it finishes, even after a second cancel.
                while not worker.done():
                    try:
                        await asyncio.shield(worker)
                    except asyncio.CancelledError:
                        continue
                    except Exception:
                        break
                if not worker.cancelled():
                    worker.exception()
                self._cleanup_temp_files(video_id)
                raise
            return True

    def _forget_download(self, video_id, task):
        if self._downloading.get(video_id) is task:
            del self._downloading[video_id]

    async def schedule_cache(self, video_id: str, webpage_url: str, metadata: Optional[dict] = None):
        """Start the download without blocking playback."""
        if not self.is_cached(video_id):
            self._start_download(video_id, webpage_url, metadata)

    async def download_and_cache(self, video_id: str, webpage_url: str, metadata: Optional[dict] = None) -> bool:
        if self.is_cached(video_id):
            return True
        # Cancelling one waiter must not release a file still being written
        # by yt-dlp in its executor thread.
        return await asyncio.shield(self._start_download(video_id, webpage_url, metadata))

    async def _download(self, video_id, audio, metadata) -> bool:
        if not isinstance(video_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", video_id):
            return False
        # The cache accepts only YouTube video IDs and never follows a
        # webpage_url supplied by an extractor or playlist.
        webpage_url = f"https://www.youtube.com/watch?v={video_id}"
        if self.is_cached(video_id):
            return True
        tmp_path = self._tmp_path(video_id)
        final_path = self._mp3_path(video_id)

        try:
            logger.info(f"[Cache] Downloading: {video_id} ({redact_input(webpage_url)})")

            ydl_opts = {
                'format': 'bestaudio[protocol=https]/best[protocol=https]',
                'outtmpl': str(tmp_path).replace('.mp3', '.%(ext)s'),
                'restrictfilenames': True,
                'noplaylist': True,
                'nocheckcertificate': False,
                'quiet': True,
                'no_warnings': True,
                'noprogress': True,
                'logger': _DownloadLogger(),
                'cachedir': False,
                'source_address': '0.0.0.0',
                'socket_timeout': 30,
                'retries': 3,
                'postprocessor_args': {'ffmpeg_i': ['-protocol_whitelist', 'file']},
                'postprocessors': [{
                    'key': 'FFmpegExtractAudio',
                    'preferredcodec': 'mp3',
                    'preferredquality': '192',
                }],
            }

            def _download():
                if attempt == 1:
                    self._cleanup_temp_files(video_id)
                with MediaDL(ydl_opts) as ydl:
                    if attempt == 1 and audio is not None:
                        # Keep MediaDL's checked HTTP downloader and local-only
                        # FFmpeg conversion. Every retry gets a fresh lookup.
                        ydl.process_info(audio)
                        return
                    status = ydl.download([webpage_url])
                    if status:
                        raise yt_dlp.utils.DownloadError(f"Downloader exited with status {status}")

            # yt-dlp's HTTP retries do not retry 403. Resolve the webpage
            # again with a fresh instance, rather than reusing the rejected
            # media URL or resuming a partial file from that request.
            for attempt in range(1, 4):
                try:
                    if not await self._download_attempt(video_id, _download):
                        return True
                except yt_dlp.utils.DownloadError as error:
                    if attempt == 3 or not re.search(r"\bHTTP(?:\s+Error)?\s+403\b", str(error), re.I):
                        raise
                    self._cleanup_temp_files(video_id)
                    delay = 2 ** attempt
                    logger.warning(
                        "[Cache] Retrying %s after HTTP 403 (attempt %d/3, delay %ds): %s",
                        video_id, attempt, delay, redact_input(error),
                    )
                    await asyncio.sleep(delay)
                else:
                    break

            if not tmp_path.is_file() or tmp_path.stat().st_size == 0:
                logger.error(f"[Cache] Download completed but MP3 file not found for {video_id}")
                self._cleanup_temp_files(video_id)
                await self._report_failure(video_id)
                return False

            # Atomic rename
            tmp_path.rename(final_path)
            logger.info(f"[Cache] Cached successfully: {video_id} ({final_path.stat().st_size / 1024 / 1024:.1f}MB)")

            # Save metadata JSON sidecar
            self._save_metadata(video_id, metadata)
            return True

        except Exception as e:
            origin = traceback.extract_tb(e.__traceback__, limit=-1)[0]
            logger.error(
                "[Cache] Download error for %s: %s at %s:%d (%s): %s",
                video_id, type(e).__name__, Path(origin.filename).name,
                origin.lineno, origin.name, redact_input(e),
            )
            await self._report_failure(video_id, e)
            self._cleanup_temp_files(video_id)
            return False

    def _save_metadata(self, video_id: str, metadata: Optional[dict]):
        """Save the metadata JSON sidecar file"""
        if not metadata:
            return
        json_path = self._json_path(video_id)
        try:
            sidecar = {
                'title': metadata.get('title', ''),
                'uploader': metadata.get('uploader', metadata.get('channel', '')),
                'duration': metadata.get('duration', 0),
                'thumbnail': f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg",
                'webpage_url': f"https://www.youtube.com/watch?v={video_id}",
                'cached_at': datetime.now(timezone.utc).isoformat(),
            }
            json_path.write_text(json.dumps(sidecar, ensure_ascii=False, indent=2), encoding='utf-8')
            entry = SearchEntry.build(video_id, sidecar)
            if entry:
                self._index[video_id] = entry
                self._index_removed.discard(video_id)
            else:
                self._index.pop(video_id, None)
                if not self._indexed:
                    self._index_removed.add(video_id)
        except Exception as e:
            logger.warning("[Cache] Failed to save metadata for %s: %s", video_id, redact_input(e))

    def get_cache_stats(self) -> dict:
        """Return cache statistics"""
        count = total_size = 0
        for path in self.cache_dir.glob("*.mp3"):
            if ".tmp." in path.name:
                continue
            try:
                info = path.stat()
            except OSError:
                continue
            if stat.S_ISREG(info.st_mode) and info.st_size > 0:
                count += 1
                total_size += info.st_size
        return {
            'total_files': count,
            'searchable': len(self._index),
            'total_size_mb': round(total_size / 1024 / 1024, 1),
            'currently_downloading': len(self._downloading),
            'downloading_ids': list(self._downloading),
            'cache_dir': str(self.cache_dir),
        }
