"""Classify user input without treating arbitrary text as a media URL."""

import re
from enum import Enum
from typing import Optional, Tuple
from urllib.parse import parse_qs, urlsplit

from ..media_policy import YOUTUBE_PAGES, SOUNDCLOUD_PAGES, valid_authority


class SourceType(Enum):
    YOUTUBE = "youtube"
    SPOTIFY = "spotify"
    SOUNDCLOUD = "soundcloud"
    APPLE_MUSIC = "apple_music"
    SEARCH_QUERY = "search_query"
    UNKNOWN = "unknown"


_VIDEO = re.compile(r"[a-zA-Z0-9_-]{11}")
_PLAYLIST = re.compile(r"[a-zA-Z0-9_-]{2,128}")
_SPOTIFY = re.compile(r"(track|album|playlist|artist)[:/]([a-zA-Z0-9]{1,64})")
# The double slash also covers a scheme anywhere in a query. Avoid matching
# an unbounded scheme prefix again at every character of a long title.
_LINK = re.compile(
    r"(?i)(?://|\\|^(?:[a-z][a-z0-9+.-]*:[^\s]|www\.)"
    r"|(?:^|\s)(?:[\w-]+\.)+[a-z]{2,}(?=[:/?#\s]|$)|(?:\d{1,3}\.){3}\d{1,3})"
)


def _youtube(parts):
    params = parse_qs(parts.query, keep_blank_values=True)
    path = parts.path.rstrip("/")
    if parts.hostname in ("youtu.be", "www.youtu.be"):
        video_id = path.removeprefix("/")
    elif path == "/watch":
        values = params.get("v", [])
        video_id = values[0] if len(values) == 1 else ""
    elif path == "/playlist":
        values = params.get("list", [])
        if len(values) == 1 and _PLAYLIST.fullmatch(values[0]):
            return "playlist", values[0]
        return None
    elif re.fullmatch(r"/(?:shorts|embed|live|watch)/[a-zA-Z0-9_-]{11}", path):
        video_id = path.rsplit("/", 1)[-1]
    else:
        return None
    return ("video", video_id) if _VIDEO.fullmatch(video_id) else None


class URLDetector:
    @classmethod
    def get_source_info(cls, value: str) -> dict:
        value = value.strip()

        def result(kind, item_id=None, content_type="track", url=None):
            return {"source_type": kind, "source_name": kind.value, "id": item_id,
                    "content_type": content_type, "original_url": url or value}

        if not value or any(ord(c) < 32 or ord(c) == 127 for c in value):
            return result(SourceType.UNKNOWN)
        if value.startswith("spotify:"):
            match = _SPOTIFY.fullmatch(value[8:])
            if match:
                return result(SourceType.SPOTIFY, match[2], match[1])
            return result(SourceType.UNKNOWN)

        candidate = value
        if not re.match(r"(?i)^https?://", candidate):
            if not _LINK.search(value):
                return result(SourceType.SEARCH_QUERY)
            candidate = "https://" + candidate
        try:
            parts = urlsplit(candidate)
            if not valid_authority(parts) or "\\" in value or any(c.isspace() for c in candidate):
                return result(SourceType.UNKNOWN)
            host = parts.hostname
        except ValueError:
            return result(SourceType.UNKNOWN)

        if host in YOUTUBE_PAGES:
            match = _youtube(parts)
            if match:
                kind, item_id = match
                path = "watch?v=" if kind == "video" else "playlist?list="
                return result(SourceType.YOUTUBE, item_id, kind, "https://www.youtube.com/" + path + item_id)
        elif host in {"open.spotify.com", "spotify.com", "www.spotify.com"}:
            path = re.sub(r"^/intl-[a-zA-Z-]+/", "/", parts.path).strip("/")
            match = _SPOTIFY.fullmatch(path)
            if match:
                return result(SourceType.SPOTIFY, match[2], match[1])
        elif host in SOUNDCLOUD_PAGES:
            path = parts.path.rstrip("/")
            if re.fullmatch(r"/[\w-]+/(?:sets/)?[\w-]+(?:/s-[\w-]+)?", path) or (
                host == "on.soundcloud.com" and re.fullmatch(r"/[\w-]+", path)
            ):
                url = f"https://{host}{path}"
                return result(SourceType.SOUNDCLOUD, url, url=url)
        elif host == "music.apple.com":
            match = re.fullmatch(r"/(?:[a-zA-Z]{2}/)?(album|song|playlist)/[^/]+/([\w.-]+)/?", parts.path)
            if match:
                return result(SourceType.APPLE_MUSIC, match[2], match[1])
        return result(SourceType.UNKNOWN)

    @classmethod
    def detect_source(cls, value: str) -> Tuple[SourceType, Optional[str]]:
        info = cls.get_source_info(value)
        return info["source_type"], info["id"]
