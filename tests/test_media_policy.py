import io
import socket
from types import SimpleNamespace
from urllib.parse import urljoin
from unittest.mock import AsyncMock, Mock

import pytest
import requests
from urllib3.response import HTTPResponse
from yt_dlp.networking.exceptions import RequestError
from yt_dlp.utils import DownloadError

from music_bot import Music, YTDLSource
from src.audio.media_stream import MediaStream
from src.audio.ffmpeg_optimizer import _PipeAudio
from src.cache.audio_cache import AudioCacheManager
from src.media_policy import MediaDL, MediaPolicyError, PublicConnection, restricted_session
from src.sources import SourceResolver, SourceType, URLDetector


ID = "jNQXAC9IVRw"
WATCH = f"https://www.youtube.com/watch?v={ID}"
MEDIA = "https://media.googlevideo.com/videoplayback"
FOREIGN = "https://audio.example.invalid/track.mp3"


@pytest.mark.parametrize("value", [
    FOREIGN, "http://127.0.0.1/music.mp3", "https://[::1]/", "https://192.168.0.1/",
    "//audio.example.invalid/a", "file:///example", "ftp://audio.example.invalid/a",
    f"https://youtube.com.example.invalid/watch?v={ID}",
    f"https://youtube.com@audio.example.invalid/watch?v={ID}",
    f"https://www.youtube.com:8443/watch?v={ID}",
    f"https://www.youtube.com\\@audio.example.invalid/watch?v={ID}",
    f"https://audio.example.invalid/?url={WATCH}", "https://youtube.com/redirect?q=foo",
    f"https://www.youtube.com/watch?v={ID}&v={ID}", "https://www.youtube.com/track.mp3",
    "https://music.apple.com.invalid/kr/song/track/123",
    "https://soundcloud.com.example.invalid/artist/title",
    "music https://audio.example.invalid/track", "https://www.you\ntube.com/watch?v=" + ID,
    "https://media.googlevideo.com/videoplayback", "https://www.youtube.com./watch?v=" + ID,
])
async def test_unsupported_input_rejected_before_voice_or_extraction(value, monkeypatch):
    assert URLDetector.detect_source(value)[0] == SourceType.UNKNOWN
    assert await SourceResolver().resolve_to_youtube(value) == []
    player = Music(Mock())
    player.join_logic = AsyncMock()
    interaction = SimpleNamespace(response=AsyncMock())
    await Music.play.callback(player, interaction, value)
    player.join_logic.assert_not_awaited()
    response = interaction.response.send_message
    response.assert_awaited_once()
    assert response.await_args.kwargs["ephemeral"]
    assert value not in response.await_args.args[0]


@pytest.mark.parametrize(("value", "kind", "identifier"), [
    ("The Example - Title (Live)", SourceType.SEARCH_QUERY, None),
    ("오늘의 노래", SourceType.SEARCH_QUERY, None),
    (f"youtu.be/{ID}?si=x", SourceType.YOUTUBE, ID),
    (f"https://music.youtube.com/watch?v={ID}&list=RD{ID}", SourceType.YOUTUBE, ID),
    (f"https://WWW.YOUTUBE.COM:443/shorts/{ID}", SourceType.YOUTUBE, ID),
    ("https://www.youtube.com/playlist?list=PLexample", SourceType.YOUTUBE, "PLexample"),
    ("https://open.spotify.com/intl-ko/track/abc123", SourceType.SPOTIFY, "abc123"),
    ("spotify:track:abc123", SourceType.SPOTIFY, "abc123"),
    ("https://soundcloud.com/artist/song", SourceType.SOUNDCLOUD, "https://soundcloud.com/artist/song"),
    ("https://music.apple.com/kr/song/name/1234", SourceType.APPLE_MUSIC, "1234"),
])
def test_supported_inputs(value, kind, identifier):
    assert URLDetector.detect_source(value) == (kind, identifier)


def fake_network(monkeypatch, locations):
    sent = []

    def send(adapter, request, **kwargs):
        sent.append(request.url)
        assert kwargs["verify"] is True and not kwargs["proxies"]
        response = requests.Response()
        response.request = request
        response.url = request.url
        response.raw = HTTPResponse(body=io.BytesIO(b"payload"), preload_content=False)
        response.status_code, target = locations.pop(0)
        if target:
            response.headers["location"] = target
        return response

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    return sent


@pytest.mark.parametrize("code", [301, 302, 303, 307, 308])
@pytest.mark.parametrize("purpose,first", [
    ("stream", MEDIA), ("spotify", "https://api.spotify.com/v1/"), ("metadata", WATCH),
])
def test_second_redirect_is_blocked_before_sending(monkeypatch, purpose, first, code):
    sent = fake_network(monkeypatch, [(302, "/next"), (code, FOREIGN)])
    with restricted_session(purpose) as session, pytest.raises(MediaPolicyError):
        session.get(first)
    assert sent == [first, urljoin(first, "/next")]


def test_ytdlp_uses_only_checked_transport(monkeypatch):
    sent = fake_network(monkeypatch, [(302, "//audio.example.invalid/media")])
    with MediaDL({"quiet": True}) as ydl:
        with pytest.raises(RequestError):
            ydl.urlopen(WATCH)
        with pytest.raises(RequestError):
            ydl.urlopen(FOREIGN)
        with pytest.raises(DownloadError):
            ydl.dl("unused", {"url": MEDIA, "protocol": "m3u8_native"})
        for field in ("section_start", "section_end"):
            with pytest.raises(DownloadError):
                ydl.dl("unused", {"url": MEDIA, "protocol": "https", field: 3})
    assert sent == [WATCH]


@pytest.mark.parametrize("location", [WATCH, "https://soundcloud.com/artist/song", FOREIGN])
def test_ytdlp_download_redirects_stay_on_media_hosts(monkeypatch, tmp_path, location):
    next_media = "https://second.googlevideo.com/next"
    sent = fake_network(monkeypatch, [(302, next_media), (307, location), (200, None)])
    with MediaDL({"quiet": True, "retries": 0, "noprogress": True}) as ydl:
        with pytest.raises((DownloadError, RequestError)):
            ydl.dl(str(tmp_path / "audio.m4a"), {"url": MEDIA, "protocol": "https", "ext": "m4a"})
    assert sent == [MEDIA, next_media]
    assert not list(tmp_path.iterdir())


def test_ytdlp_download_can_redirect_between_media_hosts(monkeypatch, tmp_path):
    next_media = "https://second.googlevideo.com/next"
    sent = fake_network(monkeypatch, [(302, next_media), (200, None)])
    target = tmp_path / "audio.m4a"
    with MediaDL({"quiet": True, "retries": 0, "noprogress": True}) as ydl:
        ydl.dl(str(target), {"url": MEDIA, "protocol": "https", "ext": "m4a"})
    assert sent == [MEDIA, next_media]
    assert target.read_bytes() == b"payload"


def test_redirect_to_permitted_host_rechecks_resolved_address(monkeypatch):
    initial = requests.Response()
    initial.status_code = 302
    initial.headers["Location"] = "https://second.googlevideo.com/next"
    initial.url = MEDIA
    initial.raw = io.BytesIO(b"")
    send = requests.adapters.HTTPAdapter.send

    def first_response(adapter, request, **kwargs):
        if request.url == MEDIA:
            initial.request = request
            return initial
        return send(adapter, request, **kwargs)

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", first_response)
    dns = Mock(return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.168.0.1", 443))])
    monkeypatch.setattr(socket, "getaddrinfo", dns)
    sock = Mock()
    monkeypatch.setattr(socket, "socket", sock)
    with restricted_session("stream") as session, pytest.raises(MediaPolicyError):
        session.get(MEDIA)
    assert dns.call_args.args[0] == "second.googlevideo.com"
    sock.assert_not_called()


def test_stream_rejects_downgrade_and_does_not_retry_denial(monkeypatch):
    sent = fake_network(monkeypatch, [(302, "http://media.googlevideo.com/next")])
    stream = MediaStream(MEDIA)
    assert stream.read(1024) == b""
    assert sent == [MEDIA]
    assert stream.closed.is_set()


def test_range_retry_checks_redirect_before_contacting_target(monkeypatch):
    sent = fake_network(monkeypatch, [(302, FOREIGN)])
    stream = MediaStream(MEDIA)
    stream.response = SimpleNamespace(raw=io.BytesIO(b"part"), close=Mock())
    stream.length = 8
    assert stream.read(4) == b"part"
    assert stream.read(4) == b""
    assert sent == [MEDIA]
    assert stream.closed.is_set()


def test_range_reconnect_continues_at_exact_offset(monkeypatch):
    stream = MediaStream(MEDIA)
    stream.response = SimpleNamespace(raw=io.BytesIO(b"part"), close=Mock())
    stream.length = 8
    resumed = SimpleNamespace(
        status_code=206, headers={"Content-Range": "bytes 4-7/8"}, raw=io.BytesIO(b"more"),
        close=Mock(), raise_for_status=Mock(),
    )
    get = Mock(return_value=resumed)
    monkeypatch.setattr(stream.session, "get", get)
    assert stream.read(4) + stream.read(4) == b"partmore"
    assert get.call_args.kwargs["headers"]["Range"] == "bytes=4-"
    assert stream.read(4) == b""
    assert stream.closed.is_set()


@pytest.mark.parametrize("location", [
    "http://media.googlevideo.com/next", "https://media.googlevideo.com:8443/next",
    "https://name@media.googlevideo.com/next", "//127.0.0.1/next", "//[::1]/next", "file:///example",
    "https://media.googlevideo.com.example.invalid/next", "https://www.youtube.com/watch?v=anything",
])
def test_stream_redirect_cannot_widen_its_scope(monkeypatch, location):
    sent = fake_network(monkeypatch, [(302, location)])
    with restricted_session("stream") as session, pytest.raises(MediaPolicyError):
        session.get(MEDIA)
    assert sent == [MEDIA]


def test_permitted_redirects_reach_only_media_hosts(monkeypatch):
    other = "https://next.googlevideo.com/audio"
    sent = fake_network(monkeypatch, [(307, other), (200, None)])
    with restricted_session("stream") as session:
        with session.get(MEDIA, stream=True) as response:
            assert response.status_code == 200
    assert sent == [MEDIA, other]


def test_skip_during_http_read_does_not_touch_cleared_process():
    pipe = Mock()
    audio = SimpleNamespace(_process=SimpleNamespace(stdin=pipe), BLOCKSIZE=8192)
    stream = MediaStream(MEDIA)

    def read_while_skipped(size):
        stream.closed.set()
        audio._process = None
        return b"late frame"

    stream.read = read_while_skipped
    stream.close = Mock(wraps=stream.close)
    _PipeAudio._pipe_writer(audio, stream)
    pipe.write.assert_not_called()
    pipe.close.assert_called_once()
    stream.close.assert_called_once()


def test_mixed_public_and_private_dns_never_connects(monkeypatch):
    addresses = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 443))
                 for ip in ("1.1.1.1", "10.0.0.2")]
    monkeypatch.setattr(socket, "getaddrinfo", Mock(return_value=addresses))
    sock = Mock()
    monkeypatch.setattr(socket, "socket", sock)
    with restricted_session("stream") as session, pytest.raises(MediaPolicyError):
        session.get(MEDIA, timeout=2)
    sock.assert_not_called()


def test_dns_is_resolved_once_and_numeric_address_used(monkeypatch):
    address = ("1.1.1.1", 443)
    lookup = Mock(return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", address)])
    sock = Mock()
    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    monkeypatch.setattr(socket, "socket", Mock(return_value=sock))
    conn = PublicConnection("media.googlevideo.com", 443, timeout=4)
    assert conn._new_conn() is sock
    lookup.assert_called_once()
    sock.connect.assert_called_once_with(address)
    assert conn.host == "media.googlevideo.com"


async def test_untrusted_media_result_cannot_start_cache_or_ffmpeg(monkeypatch):
    schedule = AsyncMock()
    monkeypatch.setattr("music_bot.audio_cache_manager.schedule_cache", schedule)
    with pytest.raises(MediaPolicyError):
        await YTDLSource._stream_track({"id": ID, "url": FOREIGN + "?source=googlevideo.com"}, WATCH)
    schedule.assert_not_awaited()


async def test_cache_uses_only_canonical_youtube_address(tmp_path, monkeypatch):
    cache = AudioCacheManager(tmp_path)
    download = Mock(return_value=1)
    monkeypatch.setattr(MediaDL, "download", download)
    assert not await cache.download_and_cache(ID, FOREIGN)
    download.assert_called_once_with([WATCH])
    assert not await cache.download_and_cache("../bad", FOREIGN)
    assert download.call_count == 1
