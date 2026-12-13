import discord
import logging
import os
from contextlib import suppress
from typing import Dict, Any, Optional

from ..utils.redaction import redact_input
from .media_stream import MediaStream

logger = logging.getLogger(__name__)


class _PipeAudio(discord.FFmpegPCMAudio):
    def __init__(self, stream, **options):
        self.stream = stream
        super().__init__(stream, pipe=True, **options)

    def _pipe_writer(self, source):
        # discord.py clears its process/pipe attributes on skip, even if a
        # network read is still pending. Keep the original pipe for this run.
        pipe = getattr(self._process, "stdin", None)
        try:
            while pipe is not None and not source.closed.is_set():
                chunk = source.read(self.BLOCKSIZE)
                if not chunk or source.closed.is_set():
                    break
                pipe.write(chunk)
                # Partial network reads can be smaller than stdin's buffer.
                # Deliver them before waiting for the next network read.
                pipe.flush()
        except (ValueError, OSError) as error:
            if not source.closed.is_set():
                logger.warning("FFmpeg input closed (%s)", type(error).__name__)
        finally:
            if pipe is not None:
                with suppress(ValueError, OSError):
                    pipe.close()
            source.close()

    def cleanup(self):
        # The writer owns the HTTP response. Closing it from this thread
        # during a blocking read can race urllib3's response cleanup.
        self.stream.closed.set()
        super().cleanup()
        if not getattr(self, "_pipe_writer_thread", None):
            self.stream.close()


class FFmpegOptimizer:
    """FFmpeg pipeline optimization class"""

    # The player passes local files or a validated byte stream to FFmpeg.
    @classmethod
    def get_optimized_options(cls, source_type: str = 'youtube', bitrate_kbps: Optional[int] = None) -> Dict[str, str]:
        """Return optimized FFmpeg options for the given source type

        Args:
            source_type: Source type ('youtube', 'spotify', 'local')
            bitrate_kbps: Bitrate (kbps); defaults are used when None

        Returns:
            Optimized FFmpeg options dictionary
        """
        # FFmpeg 7 uses fd: for stdin, earlier builds use pipe:.
        protocol = "file" if source_type == "local" else "pipe,fd"
        options = {"before_options": f"-protocol_whitelist {protocol}", "options": "-vn"}

        # Apply dynamic bitrate
        if bitrate_kbps:
            # Remove any existing bitrate setting and apply the new one
            import re
            options['options'] = re.sub(r'-b:a \d+k', f'-b:a {bitrate_kbps}k', options['options'])
            if '-b:a' not in options['options']:
                options['options'] += f' -b:a {bitrate_kbps}k'

        return options

    @classmethod
    def create_audio_source(cls, source_url: str, *,
                          volume: float = 0.5,
                          options: Optional[Dict[str, str]] = None,
                          source_type: str = 'youtube',
                          bitrate_kbps: Optional[int] = None,
                          http_headers: Optional[Dict[str, str]] = None) -> discord.PCMVolumeTransformer:
        """Create an optimized audio source

        Args:
            source_url: Stream URL
            volume: Initial volume (0.0-1.0)
            options: Custom FFmpeg options (defaults are used if omitted)
            source_type: Source type
            bitrate_kbps: Bitrate (kbps)
            http_headers: Format headers for the validated HTTPS reader.

        Returns:
            PCMVolumeTransformer instance
        """
        if options is None:
            options = cls.get_optimized_options(source_type, bitrate_kbps)

        try:
            if source_type == "local":
                if not os.path.isabs(source_url) or not os.path.isfile(source_url):
                    raise ValueError("Invalid local cache path")
                source = discord.FFmpegPCMAudio(
                    source_url, before_options="-protocol_whitelist file", options=options["options"],
                )
            else:
                stream = MediaStream(source_url, http_headers)
                source = _PipeAudio(
                    stream, before_options="-protocol_whitelist pipe,fd", options=options["options"],
                )
            return discord.PCMVolumeTransformer(source, volume=volume)
        except Exception as e:
            logger.error("Failed to create audio source: %s", redact_input(e))
            raise

    @staticmethod
    def validate_opus_loaded() -> bool:
        """Check whether the Opus library is loaded"""
        if not discord.opus.is_loaded():
            logger.warning("Opus is not loaded, attempting to load...")
            opus_paths = [
                '/opt/homebrew/lib/libopus.0.dylib',  # macOS ARM64 (M1/M2) - Homebrew
                '/opt/homebrew/lib/libopus.dylib',    # macOS (Homebrew)
                '/usr/local/lib/libopus.0.dylib',     # macOS Intel
                '/usr/local/lib/libopus.dylib',       # macOS (alternative)
                '/usr/lib/x86_64-linux-gnu/libopus.so.0',  # Ubuntu/Debian (Docker)
                '/usr/lib/aarch64-linux-gnu/libopus.so.0', # Ubuntu/Debian ARM64
                '/usr/lib/libopus.so.0',               # Other Linux
                'libopus.0.dylib',
                'libopus.dylib',
                'libopus',
                'opus'
            ]

            for path in opus_paths:
                try:
                    discord.opus.load_opus(path)
                    logger.info(f"Successfully loaded Opus from: {path}")
                    return True
                except Exception:
                    continue

            logger.error("Failed to load Opus library from any known path")
            return False

        return True
