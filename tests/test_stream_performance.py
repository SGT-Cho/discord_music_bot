import io
import shutil
import subprocess
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import requests
import pytest
from urllib3.response import HTTPResponse

from src.audio.ffmpeg_optimizer import _PipeAudio
from src.audio.media_stream import MediaStream


MEDIA = "https://media.googlevideo.com/videoplayback"


class Bursts(io.RawIOBase):
    def __init__(self, payload, chunk_size=1024):
        self.payload = io.BytesIO(payload)
        self.chunk_size = chunk_size
        self.calls = 0

    def readable(self):
        return True

    def readinto(self, target):
        self.calls += 1
        chunk = self.payload.read(min(len(target), self.chunk_size))
        target[:len(chunk)] = chunk
        return len(chunk)


def test_stream_delivers_first_available_chunk_without_accumulating_a_full_block():
    payload = bytes(range(256)) * 32
    transport = Bursts(payload)
    raw = HTTPResponse(body=io.BufferedReader(transport), preload_content=False)
    stream = MediaStream(MEDIA)
    stream.response = SimpleNamespace(raw=raw, close=raw.close)
    stream.length = len(payload)
    try:
        first = stream.read(8192)
        assert first == payload[:1024]
        assert transport.calls == 1
        assert stream.offset == len(first)
        received = bytearray(first)
        while chunk := stream.read(8192):
            received.extend(chunk)
        assert received == payload
        assert stream.offset == len(payload)
        assert stream.closed.is_set()
    finally:
        stream.close()


def test_partial_reads_resume_from_the_last_delivered_byte(monkeypatch):
    stream = MediaStream(MEDIA)
    first = SimpleNamespace(
        read1=Mock(side_effect=[b"start", requests.ConnectionError()]),
        read=Mock(side_effect=AssertionError("Unexpected full-block read")),
    )
    stream.response = SimpleNamespace(raw=first, close=Mock())
    stream.length = 8
    resumed = SimpleNamespace(
        status_code=206, headers={"Content-Range": "bytes 5-7/8"},
        raw=io.BytesIO(b"end"), close=Mock(), raise_for_status=Mock(),
    )
    get = Mock(return_value=resumed)
    monkeypatch.setattr(stream.session, "get", get)
    try:
        assert stream.read(8192) + stream.read(8192) == b"startend"
        assert get.call_args.kwargs["headers"]["Range"] == "bytes=5-"
        assert stream.offset == 8
        assert stream.read(8192) == b""
    finally:
        stream.close()


def test_pipe_flushes_partial_input_before_reading_from_network_again():
    class Destination(io.RawIOBase):
        def __init__(self):
            self.data = bytearray()

        def writable(self):
            return True

        def write(self, data):
            self.data.extend(data)
            return len(data)

    destination = Destination()
    pipe = io.BufferedWriter(destination, buffer_size=8192)
    stream = SimpleNamespace(closed=threading.Event(), close=Mock())

    def read(size):
        if stream.read.call_count == 1:
            return b"header"
        assert destination.data == b"header"
        return b""

    stream.read = Mock(side_effect=read)
    audio = SimpleNamespace(_process=SimpleNamespace(stdin=pipe), BLOCKSIZE=8192)
    _PipeAudio._pipe_writer(audio, stream)
    assert destination.data == b"header"
    assert pipe.closed
    stream.close.assert_called_once()


def test_skip_during_partial_read_stops_without_filling_the_block():
    stream = MediaStream(MEDIA)

    class StopAfterFirstBurst(Bursts):
        def readinto(self, target):
            size = super().readinto(target)
            stream.closed.set()
            return size

    transport = StopAfterFirstBurst(b"x" * 8192)
    raw = HTTPResponse(body=io.BufferedReader(transport), preload_content=False)
    stream.response = SimpleNamespace(raw=raw, close=raw.close)
    pipe = Mock()
    audio = SimpleNamespace(_process=SimpleNamespace(stdin=pipe), BLOCKSIZE=8192)
    _PipeAudio._pipe_writer(audio, stream)
    assert transport.calls == 1
    pipe.write.assert_not_called()
    pipe.close.assert_called_once()
    assert raw.closed


def test_reader_without_read1_remains_compatible():
    stream = MediaStream(MEDIA)
    raw = SimpleNamespace(read=Mock(side_effect=[b"audio", b""]))
    stream.response = SimpleNamespace(raw=raw, close=Mock())
    try:
        assert stream.read(8192) == b"audio"
        assert stream.read(8192) == b""
        assert stream.closed.is_set()
    finally:
        stream.close()


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="FFmpeg is required for synthetic decoding")
@pytest.mark.parametrize("extension,codec", [
    ("wav", ["-c:a", "pcm_s16le"]),
    ("mp3", ["-c:a", "libmp3lame", "-b:a", "128k"]),
    ("m4a", ["-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart"]),
    ("webm", ["-c:a", "libopus", "-b:a", "128k"]),
])
def test_partial_input_preserves_decoded_audio_and_closes_writer(tmp_path, extension, codec):
    path = tmp_path / ("tone." + extension)
    subprocess.run([
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi",
        "-i", "sine=frequency=440:sample_rate=48000", "-t", "0.4", "-ac", "2",
        *codec, str(path),
    ], check=True, timeout=15)
    payload = path.read_bytes()
    decoded = []
    for partial in (False, True):
        body = io.BufferedReader(Bursts(payload, 73)) if partial else io.BytesIO(payload)
        raw = HTTPResponse(body=body, preload_content=False)
        stream = MediaStream(MEDIA)
        stream.response = SimpleNamespace(raw=raw, close=raw.close)
        stream.length = len(payload)
        stderr = (tmp_path / f"decoder-{partial}.log").open("wb")
        source = _PipeAudio(
            stream, before_options="-protocol_whitelist pipe,fd", options="-vn",
            stderr=stderr,
        )
        frames = []
        errors = []

        def read_frames():
            try:
                while frame := source.read():
                    frames.append(frame)
            except Exception as error:
                errors.append(error)

        reader = threading.Thread(target=read_frames, daemon=True)
        try:
            reader.start()
            reader.join(timeout=10)
            assert not reader.is_alive()
            assert not errors
            assert len(frames) >= 19
            assert all(len(frame) == 3840 for frame in frames)
            decoded.append(b"".join(frames))
        finally:
            source.cleanup()
            reader.join(timeout=2)
            source._pipe_writer_thread.join(timeout=2)
            stderr.close()
        assert not source._pipe_writer_thread.is_alive()
        assert stream.closed.is_set() and raw.closed
    assert decoded[0] == decoded[1]
