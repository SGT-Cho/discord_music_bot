"""Feed validated media bytes to a network-disabled FFmpeg input."""

import logging
import re
import threading

import requests
import urllib3

from ..media_policy import check_url, restricted_session, stream_headers


logger = logging.getLogger(__name__)


class MediaStream:
    """A blocking reader used only by discord.py's FFmpeg pipe writer."""

    def __init__(self, url, headers=None):
        check_url(url, "stream")
        self.url = url
        self.headers = stream_headers(headers)
        self.session = restricted_session("stream")
        self.response = None
        self.offset = 0
        self.length = None
        self.reconnects = 0
        self.closed = threading.Event()

    def _connect(self):
        headers = self.headers.copy()
        if self.offset:
            headers["Range"] = f"bytes={self.offset}-"
        self.response = self.session.get(self.url, headers=headers, stream=True, timeout=(8, 15))
        self.response.raise_for_status()
        if self.response.status_code == 206:
            span = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", self.response.headers.get("Content-Range", ""))
            if (not span or int(span[1]) != self.offset or not self.offset <= int(span[2]) < int(span[3])
                    or (self.length is not None and int(span[3]) != self.length)):
                raise ValueError("Invalid stream offset")
            self.length = int(span[3])
        elif self.offset or self.response.status_code != 200:
            raise ValueError("Cannot resume this stream")
        elif "Content-Length" in self.response.headers:
            self.length = int(self.response.headers["Content-Length"])

    def read(self, size):
        # discord.py needs EOF on failure to close FFmpeg's stdin. Throwing
        # from its writer thread would leave the reader waiting indefinitely.
        while not self.closed.is_set():
            try:
                if self.response is None:
                    self._connect()
                # Pass available bytes to FFmpeg without waiting for an entire
                # block. The HTTP reader may receive a smaller TLS/socket chunk.
                raw = self.response.raw
                data = getattr(raw, "read1", raw.read)(size)
                if data:
                    self.offset += len(data)
                    return data
                if self.length is None or self.offset >= self.length:
                    break
            except (urllib3.exceptions.HTTPError, requests.ConnectionError, requests.Timeout):
                pass
            except (requests.RequestException, ValueError, OSError) as error:
                logger.warning("[Playback] Media request failed (%s)", type(error).__name__)
                break
            if self.response is not None:
                self.response.close()
                self.response = None
            if self.reconnects >= 3:
                logger.warning("[Playback] Media reconnect limit reached")
                break
            self.reconnects += 1
        self.close()
        return b""

    def close(self):
        self.closed.set()
        if self.response is not None:
            self.response.close()
        self.session.close()
