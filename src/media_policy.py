"""The only network transport for user-requested media and metadata."""

import ipaddress
import re
import socket
from contextlib import contextmanager
from urllib.parse import urljoin, urlsplit

import requests
import urllib3
import yt_dlp
from yt_dlp.downloader import get_suitable_downloader
from yt_dlp.downloader.http import HttpFD
from yt_dlp.networking._requests import RequestsRH
from yt_dlp.networking.exceptions import RequestError


YOUTUBE_PAGES = frozenset({
    "youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com",
    "youtu.be", "www.youtu.be", "youtube-nocookie.com", "www.youtube-nocookie.com",
})
SOUNDCLOUD_PAGES = frozenset({
    "soundcloud.com", "www.soundcloud.com", "m.soundcloud.com", "on.soundcloud.com",
})
_METADATA = YOUTUBE_PAGES | SOUNDCLOUD_PAGES | {
    "youtubei.googleapis.com", "youtube.googleapis.com", "i.ytimg.com",
    "api.soundcloud.com", "api-v2.soundcloud.com", "a-v2.sndcdn.com",
    "i1.sndcdn.com", "a1.sndcdn.com",
}
_HOST = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}")


class MediaPolicyError(ValueError):
    """Safe error without the rejected target or its network address."""

    def __init__(self):
        super().__init__("Media destination is not allowed")


def valid_authority(parts):
    # Input links may use plain HTTP. They are canonicalized to HTTPS before
    # use. Transport URLs, including every redirect, must already be HTTPS.
    host = parts.hostname
    return bool(host and parts.scheme in {"http", "https"} and parts.netloc.isascii()
                and _HOST.fullmatch(host) and parts.netloc.lower() in {host, host + ":443"})


def is_stream_url(url):
    try:
        check_url(url, "stream")
        return True
    except MediaPolicyError:
        return False


def check_url(url, purpose) -> str:
    """Validate a destination and return the scope for its next redirect."""
    if not isinstance(url, str) or "\\" in url or re.search(r"[\x00-\x20\x7f]", url):
        raise MediaPolicyError()
    try:
        parts = urlsplit(url)
        if parts.scheme != "https" or not valid_authority(parts):
            raise MediaPolicyError()
        host = parts.hostname
    except ValueError:
        raise MediaPolicyError() from None
    if purpose == "spotify" and host in {"api.spotify.com", "accounts.spotify.com"}:
        return purpose
    if purpose == "metadata" and host in _METADATA:
        return purpose
    if purpose in {"metadata", "stream"} and host.endswith(".googlevideo.com"):
        # yt-dlp uses one session for extraction and cache downloads. A media
        # transfer must not redirect back into the broader metadata allowlist.
        return "stream"
    raise MediaPolicyError()


class PublicConnection(urllib3.connection.HTTPSConnection):
    """Connect to a checked numeric address while preserving TLS SNI and hostname."""

    def _new_conn(self):
        try:
            addresses = socket.getaddrinfo(self.host, self.port, type=socket.SOCK_STREAM)
        except OSError as exc:
            raise urllib3.exceptions.NewConnectionError(self, "Media DNS lookup failed") from exc
        for _, _, _, _, address in addresses:
            ip = ipaddress.ip_address(address[0])
            if not ip.is_global or ip.is_multicast or ip.is_reserved or getattr(ip, "ipv4_mapped", None):
                raise MediaPolicyError()
        for family, kind, proto, _, address in addresses:
            if self.source_address and family != socket.AF_INET:
                continue
            sock = socket.socket(family, kind, proto)
            try:
                for option in self.socket_options or ():
                    sock.setsockopt(*option)
                sock.settimeout(self.timeout)
                if self.source_address:
                    sock.bind(self.source_address)
                sock.connect(address)
                return sock
            except OSError:
                sock.close()
        raise urllib3.exceptions.NewConnectionError(self, "Media connection failed")


class PublicPool(urllib3.HTTPSConnectionPool):
    ConnectionCls = PublicConnection


class MediaAdapter(requests.adapters.HTTPAdapter):
    def __init__(self, purpose):
        self.purpose = purpose
        super().__init__(max_retries=0)

    def init_poolmanager(self, *args, **kwargs):
        super().init_poolmanager(*args, **kwargs)
        # This mapping is shared by default. Never modify other clients.
        self.poolmanager.pool_classes_by_scheme = {"https": PublicPool}

    def send(self, request, **kwargs):
        redirect_scope = check_url(request.url, self.purpose)
        request.headers.pop("Host", None)
        response = super().send(request, **{**kwargs, "proxies": {}, "verify": True})
        if response.is_redirect:
            try:
                location = response.headers["Location"]
                if "\\" in location or re.search(r"[\x00-\x1f\x7f]", location):
                    raise MediaPolicyError()
                check_url(urljoin(request.url, location), redirect_scope)
            except ValueError:
                response.close()
                raise MediaPolicyError() from None
        return response


def restricted_session(purpose, session=None):
    session = session or requests.Session()
    session.trust_env = False
    session.max_redirects = 5
    for adapter in session.adapters.values():
        adapter.close()
    session.adapters.clear()
    session.mount("https://", MediaAdapter(purpose))
    return session


def stream_headers(headers):
    allowed = {"user-agent", "accept", "accept-language", "origin", "referer"}
    selected = {key: value for key, value in (headers or {}).items()
                if key.lower() in allowed and value}
    selected["Accept-Encoding"] = "identity"
    return selected


@contextmanager
def open_stream(info, timeout):
    check_url(info["url"], "stream")
    with restricted_session("stream") as session:
        with session.get(info["url"], headers=stream_headers(info.get("http_headers")),
                         timeout=timeout, stream=True) as response:
            response.raise_for_status()
            yield response.raw


class MediaRH(RequestsRH):
    def _create_instance(self, *args, **kwargs):
        return restricted_session("metadata", super()._create_instance(*args, **kwargs))

    def _send(self, request):
        try:
            return super()._send(request)
        except MediaPolicyError:
            raise RequestError("Media destination is not allowed") from None


class MediaDL(yt_dlp.YoutubeDL):
    """Prevent fallback to a second, unguarded yt-dlp HTTP implementation."""

    def build_request_director(self, handlers, preferences=None):
        return super().build_request_director([MediaRH])

    def urlopen(self, req):
        url = req if isinstance(req, str) else getattr(req, "url", getattr(req, "full_url", None))
        try:
            check_url(url, "metadata")
        except MediaPolicyError:
            raise RequestError("Media destination is not allowed") from None
        return super().urlopen(req)

    def dl(self, name, info, subtitle=False, test=False):
        # External or manifest downloaders can follow redirects independently.
        if (info.get("protocol") != "https" or not is_stream_url(info.get("url"))
                or info.get("requested_formats") or info.get("fragments")
                or info.get("section_start") is not None or info.get("section_end") is not None
                or get_suitable_downloader(info.copy(), self.params, to_stdout=name == "-") is not HttpFD):
            raise yt_dlp.utils.DownloadError("Unsupported audio transport")
        return super().dl(name, info, subtitle=subtitle, test=test)
